"""Inject only at local evidence boundaries. All scheduler responses are synthetic."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path

import pytest

from ag import _autonomy_store as disk, autonomy, autonomy_submission as records
from ag import budget, config, locks, monitor, state, study
from ag.transport import Result
from test_core import cfg
from test_monitor import identity
from test_monitor_resilience import Clock
from test_shared_cluster_caps import shared, reserve, row
from test_slurm import multi, prepare, SlurmFake
from test_t267_writer_scan import append_writer, finish_writer, writers_for


@pytest.fixture
def sample(multi, tmp_path, monkeypatch, identity):
    path, manifest = prepare(multi, tmp_path)
    entry = config.select_cluster(multi, 'batch')
    budget.write(entry, dict(cluster='batch', attempts={}))
    group = writers_for(path.parent.parent)
    append_writer(group, path.parent.parent, 1, action='submit', ids=[path.name])
    fake = SlurmFake(entry)
    clock = Clock(monkeypatch)
    schedule = monitor.Sampling(30)
    rounds, waits, publications = [], [], []
    read, publish = budget.shared_ledgers, monitor.publish

    def counted(*args, **kwargs):
        rounds.append(clock.tick)
        return read(*args, **kwargs)

    def sleep(delay):
        assert records._CAPTURE_READS.get() is None
        with (Path(entry['_config_dir']) / 'submit.lock').open('a') as mutex:
            fcntl.flock(mutex.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with records.machine_lock(create=False):
            with disk.manual_writers(group.name) as store:
                with os.fdopen(store.open(f'{1:032x}.claim.json', os.O_RDONLY), 'rb') as handle:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        waits.append(delay)
        clock.advance(delay)

    def publishing(root, value):
        publications.append(value)
        publish(root, value)

    monkeypatch.setattr(monitor.time, 'sleep', sleep)
    monkeypatch.setattr(budget, 'shared_ledgers', counted)
    monkeypatch.setattr(monitor, 'publish', publishing)

    def run():
        result = monitor.sample(entry, fake, 30, schedule=schedule)
        assert publications.pop() is result and not publications
        return result

    return run, rounds, waits, fake, group, path, manifest, clock


def inject(monkeypatch, at, action):
    if at == 'verify':
        verify = records._EvidenceReads.verify

        def verify_with_append(self, **kwargs):
            if self.writer_groups:
                action()
            return verify(self, **kwargs)
        monkeypatch.setattr(records._EvidenceReads, 'verify', verify_with_append)
    else:
        decode = disk.decode

        def decode_with_append(raw):
            value = decode(raw)
            if isinstance(value, dict) and value.get('schema') == 'ag-manual-writer-complete/1':
                action()
            return value
        monkeypatch.setattr(disk, 'decode', decode_with_append)


@pytest.mark.parametrize('at', ['decode', 'verify'])
def test_valid_append_recovers_before_one_probe(sample, monkeypatch, at):
    run, rounds, waits, fake, group, path, _, _ = sample
    root = path.parent.parent
    open_id = append_writer(group, root, 2, end=None)

    def change():
        if len(rounds) == 1 and not (group / (open_id + '.complete.json')).exists():
            finish_writer(group, open_id, (group / (open_id + '.claim.json')).read_bytes())
        elif len(rounds) == 2 and not (group / f'{3:032x}.claim.json').exists():
            append_writer(group, root, 3)

    inject(monkeypatch, at, change)
    snapshot = run()
    assert snapshot['ok'], snapshot['error']
    assert len(rounds) == 3 and waits == [0.1, 0.3]
    assert fake.operations() == ['monitor_probes']


def test_reservation_published_after_old_ledger_is_counted(sample, monkeypatch):
    run, rounds, waits, fake, _, path, manifest, _ = sample
    original = records.registered_submission_paths
    held = []
    unobserved = budget.shared_unobserved_cores

    def writing(*args, **kwargs):
        if not (path / '.submit-claim').exists():
            locks.claim(path / '.submit-claim')
            budget.reserve(fake.cfg, manifest, dict(cluster='batch', attempts={}))
            state.write(path, 'submitting')
            state.write(path, 'unknown')
        return original(*args, **kwargs)

    def count(*args, **kwargs):
        held.append(unobserved(*args, **kwargs))
        return held[-1]
    monkeypatch.setattr(records, 'registered_submission_paths', writing)
    monkeypatch.setattr(budget, 'shared_unobserved_cores', count)
    snapshot = run()
    assert snapshot['ok'], snapshot['error']
    assert len(rounds) == 2 and waits == [0.1] and held == [manifest['cores']]
    assert fake.operations() == ['monitor_probes']


@pytest.mark.parametrize('kind', ['continuous', 'second_corrupt', 'probe_error', 'deadline', 'late_wakeup'])
def test_limit_retains_old_generation_and_one_failure(sample, monkeypatch, kind, caplog):
    run, rounds, waits, fake, group, path, _, clock = sample
    fake.queue = Result(stdout='798|other|fixture|PENDING|4|00:01|fixture\n')
    first = run()
    assert first['ok']
    fake.calls.clear()
    fake.queue = Result(255) if kind == 'probe_error' else Result()
    history = monitor.cache_dir(fake.cfg) / 'history.jsonl'
    rounds.clear()
    if kind == 'late_wakeup':
        nap = monitor.time.sleep

        def wake_late(delay):
            nap(delay)
            clock.advance(6)
        monkeypatch.setattr(monitor.time, 'sleep', wake_late)

    def append():
        if kind == 'deadline':
            clock.advance(6)
        if kind == 'second_corrupt' and len(rounds) == 2:
            (group / f'{9:032x}.claim.json').write_bytes(b'{{')
        elif kind != 'probe_error' or len(rounds) == 1:
            append_writer(group, path.parent.parent, len(rounds) + 2)

    with monkeypatch.context() as patch:
        inject(patch, 'verify', append)
        with caplog.at_level('DEBUG', logger='ag.monitor'):
            value = run()
    assert not value['ok'] and value['last_ok_at'] == first['last_ok_at']
    assert value['own']['jobs'] == first['own']['jobs']
    assert value['sampling']['consecutive_failures'] == 1 and len(history.read_text().splitlines()) == 2
    assert fake.operations() == (['monitor_probes'] if kind == 'probe_error' else [])
    assert waits == {'continuous': [0.1, 0.3], 'deadline': []}.get(kind, [0.1])
    assert len(rounds) == {'continuous': 3, 'deadline': 1, 'late_wakeup': 1}.get(kind, 2)
    if kind == 'continuous':
        assert 'rounds=3 read_ms=0.0 wait_ms=400.0' in caplog.text
        assert run()['sampling']['consecutive_failures'] == 0
        assert fake.operations() == ['monitor_probes']


@pytest.mark.parametrize('damage', [
    'timestamp', 'orphan', 'wrong_root', 'bad_pair', 'rewrite', 'rename',
    'delete', 'linked', 'release', 'permissions', 'replace_group', 'broken_json'])
def test_append_must_be_the_only_change(sample, monkeypatch, damage, tmp_path):
    run, rounds, waits, fake, group, path, _, _ = sample

    def damage_group():
        claim = group / f'{1:032x}.claim.json'
        if damage == 'timestamp':
            os.utime(group, ns=(10, 10))
            return
        if damage == 'replace_group':
            group.rename(tmp_path / 'old')
            group.mkdir()
        if damage == 'rewrite':
            stamp = claim.stat()
            claim.write_bytes(claim.read_bytes())
            os.utime(claim, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        if damage == 'rename':
            copy = tmp_path / 'copy'
            copy.write_bytes(claim.read_bytes())
            copy.replace(claim)
        if damage == 'delete':
            claim.unlink()
        if damage == 'linked':
            os.link(claim, tmp_path / 'alias')
        if damage == 'permissions':
            claim.chmod(0o400)
        if damage == 'release':
            finish_writer(group, f'{1:032x}', claim.read_bytes(), 'release')
        added = append_writer(group, tmp_path if damage == 'wrong_root' else path.parent.parent, 2)
        if damage == 'orphan':
            (group / (added + '.claim.json')).unlink()
        if damage == 'bad_pair':
            finish_writer(group, added, b'wrong')
        if damage == 'broken_json':
            (group / (added + '.complete.json')).write_bytes(b'{}')

    inject(monkeypatch, 'verify', damage_group)
    assert not run()['ok']
    assert len(rounds) == 1 and waits == fake.operations() == []


@pytest.mark.parametrize('change', [
    'stable', 'same', 'unrelated', 'bad_hash', 'bad_ledger', 'wrong_entry', 'in_place',
    'tampered_input', 'replaced_parent', 'not_monitor', 'rewritten_old', 'invalid_mode'])
def test_missing_reservation_never_waits_for_repair(sample, monkeypatch, change, tmp_path):
    run, rounds, waits, fake, _, path, manifest, _ = sample
    original = records.registered_submission_paths
    ledger = budget.ledger_path(fake.cfg)
    original_bytes = ledger.read_bytes()
    written = []

    def publish(entry, **kwargs):
        locks.claim(path / '.submit-claim')
        newer = json.loads(original_bytes)
        if change == 'bad_ledger':
            ledger.write_text('{')
        elif change == 'same':
            budget.write(entry, newer)
        elif change != 'stable':
            if change == 'replaced_parent':
                ledger.parent.rename(tmp_path / 'old')
                ledger.parent.mkdir()
            target = dict(manifest)
            if change == 'bad_hash':
                target['bundle_sha256'] = 'a' * 64
            if change == 'unrelated':
                target['attempt_id'] = 'another'
            if change == 'tampered_input':
                (path / 'inputs/job.slurm').write_bytes(b'changed')
            if change == 'wrong_entry':
                newer['cluster'] = 'another'
            if change == 'in_place':
                newer['attempts'][path.name] = dict(state='reserved', used=0,
                    reserved=budget.requested(manifest), bundle_sha256=manifest['bundle_sha256'])
                ledger.write_text(json.dumps(newer, indent=2))
            else:
                if change == 'rewritten_old':
                    before = ledger.stat()
                    ledger.write_bytes(original_bytes.replace(b'batch', b'other'))
                    os.utime(ledger, ns=(before.st_atime_ns, before.st_mtime_ns))
                budget.reserve(entry, target, newer)
                if change == 'invalid_mode':
                    ledger.chmod(0o700)
        written.append(ledger.read_bytes())
        return original(entry, **kwargs)

    monkeypatch.setattr(records, 'registered_submission_paths', publish)
    with autonomy.manual_write_guard(fake.cfg, 'water', action='submit', attempt_ids=[path.name]):
        if change == 'not_monitor':
            with pytest.raises(ValueError, match='claimed Attempt missing'):
                budget.shared_ledgers(fake.cfg)
        else:
            assert not run()['ok']
    assert len(rounds) == 1 and waits == fake.operations() == [] and written == [ledger.read_bytes()]


def test_overtaken_inventory_is_not_a_deletion(shared, tmp_path, identity, monkeypatch):
    path, _ = prepare(shared, tmp_path)
    group = writers_for(path.parent.parent)
    samplers = [SlurmFake(config.select_cluster(shared, name)) for name in ('batch', 'trial')]
    for fake in samplers:
        budget.write(fake.cfg, dict(cluster=fake.cfg['_cluster'], attempts={}))
    records.registered_submission_paths(shared)
    stamp, waits, results = records._writer_group_stamp, [], []

    def pause_after_inventory(fd):
        old = stamp(fd)
        if not results:
            results.append(None)
            append_writer(group, path.parent.parent, 1)
            peer = samplers[1]
            with ThreadPoolExecutor(1) as pool:
                results[0] = pool.submit(monitor.sample, peer.cfg, peer, 30).result(timeout=10)
        return old

    monkeypatch.setattr(records, '_writer_group_stamp', pause_after_inventory)
    monkeypatch.setattr(monitor.time, 'sleep', waits.append)
    result = monitor.sample(samplers[0].cfg, samplers[0], 30)
    assert results[0]['ok'] and result['ok'] and waits == [0.1]
    assert all(fake.operations() == ['monitor_probes'] for fake in samplers)
    for file in group.glob(f'{1:032x}.*'):
        file.unlink()
    with pytest.raises(ValueError, match='disappeared'):
        records.registered_submission_paths(shared)


def test_group_budget_shared_across_peers_studies_and_conflicts(shared, tmp_path, monkeypatch, identity):
    shared['clusters']['trial']['resources'].update(max_committed_cores=32, max_queued_cores=12)
    _, placed = reserve(shared, tmp_path, job='123', cores=8)
    reserve(shared, tmp_path, cores=8)
    path, manifest = prepare(shared, tmp_path, 'trial', 'next')
    entry = config.select_cluster(shared, 'trial')
    budget.write(entry, dict(cluster='trial', attempts={}))
    append_writer(writers_for(path.parent.parent), path.parent.parent, 1, action='submit', ids=[path.name])
    study.init(shared, 'peer')
    root = study.locate(shared, 'peer')
    group = writers_for(root)
    append_writer(group, root, 1)
    calls, waits = [], []
    registered = records.registered_submission_paths

    def change(cfg, **kwargs):
        calls.append(cfg['_cluster'])
        if calls == ['batch', 'batch', 'trial']:
            locks.claim(path / '.submit-claim')
            budget.reserve(entry, manifest, dict(cluster='trial', attempts={}))
        return registered(cfg, **kwargs)

    def append():
        if len(calls) == 1 and not (group / f'{2:032x}.claim.json').exists():
            append_writer(group, root, 2)

    fake = SlurmFake(entry)
    fake.queue = Result(stdout=row(placed) + '456|external|fixture|PENDING|10|00:01|trial\n')
    with monkeypatch.context() as patch:
        patch.setattr(records, 'registered_submission_paths', change)
        patch.setattr(monitor.time, 'sleep', waits.append)
        inject(patch, 'verify', append)
        result = monitor.sample(entry, fake, 30)
    assert result['ok'] and waits == [0.1, 0.3]
    assert calls == ['batch', 'batch', 'trial', 'batch', 'trial']
    assert result['own']['committed_cap'] == 32 and result['own']['max_queued_cores'] == 12
    assert result['own']['cores_running'] == 8 and result['own']['cores_queued'] == 10
    assert fake.operations() == ['monitor_probes']
    assert any(w['kind'] == 'over-cap' and '16' in w['detail'] for w in result['warnings'])
    live = budget.shared_ledgers(entry)
    assert live == budget.shared_ledgers(entry, full=True)
    assert budget.shared_unobserved_cores(entry, [{'job_id': '123', 'name': placed['attempt_id']}], live) == 16
    with pytest.raises(ValueError, match='identity mismatch'):
        budget.shared_unobserved_cores(entry, [{'job_id': '123', 'name': 'foreign'}], live)


@pytest.mark.parametrize('encoding', ['utf-8-sig', 'utf-16', 'utf-32'])
def test_monitor_and_normal_budget_reject_other_encodings(sample, encoding):
    run, rounds, waits, fake, *_ = sample
    path = budget.ledger_path(fake.cfg)
    raw = path.read_text().encode(encoding)
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        budget.read(fake.cfg)
    assert not run()['ok']
    assert len(rounds) == 1 and waits == fake.operations() == [] and path.read_bytes() == raw
