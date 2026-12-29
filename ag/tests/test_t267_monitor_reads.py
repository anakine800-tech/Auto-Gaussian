"""Inject only at local evidence boundaries. All scheduler responses are synthetic."""
from concurrent.futures import ThreadPoolExecutor
import json
import os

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
def ledger_case(multi, tmp_path):
    path, manifest = prepare(multi, tmp_path)
    entry = config.select_cluster(multi, 'batch')
    budget.write(entry, dict(cluster='batch', attempts={}))
    group = writers_for(path.parent.parent)
    append_writer(group, path.parent.parent, 1, action='submit', ids=[path.name])
    return entry, group, path, manifest


def test_sampling_skips_ledger_and_writer_history(shared, tmp_path, identity, monkeypatch):
    path, placed = reserve(shared, tmp_path, job='123', cores=8)
    missing, _ = reserve(shared, tmp_path, job='456', cores=8)
    state.write(path, 'finished')
    entry = config.select_cluster(shared, 'batch')
    entry.update(expires='2000-01-01')
    entry['resources']['max_committed_cores'] = 16
    fake = SlurmFake(entry)
    fake.queue = Result(stdout=row(placed) + '789|external|fixture|PENDING|10|00:01|trial\n')

    def forbidden(*args, **kwargs):
        pytest.fail('monitor touched historical accounting')

    for name in ('shared_ledgers', 'shared_unobserved_cores', 'ledger_path', 'read'):
        monkeypatch.setattr(budget, name, forbidden)
    monkeypatch.setattr(records, 'registered_submission_paths', forbidden)
    monkeypatch.setattr(disk, 'manual_writers', forbidden)
    snapshot = monitor.sample(entry, fake, 30)
    assert snapshot['ok'] and snapshot['account_sha256']
    assert snapshot['cluster']['budget'] is None and snapshot['cluster']['expiry_warning']
    own = snapshot['own']
    assert (own['cores_running'], own['cores_queued'], own['cores_in_use'], own['committed_cap']) == (8, 10, 18, 16)
    assert (own['jobs'][0]['study'], own['jobs'][0]['attempt']) == ('water', path.name)
    assert {(w['kind'], w['attempt']) for w in snapshot['warnings']} == {
        ('absent-from-scheduler', missing.name), ('scheduler-residue', path.name), ('over-cap', None)}
    assert fake.operations() == ['monitor_probes']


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
def test_ledger_detects_valid_appends(ledger_case, monkeypatch, at):
    entry, group, path, _ = ledger_case
    root = path.parent.parent
    open_id = append_writer(group, root, 2, end=None)

    def change():
        if number == 1 and not (group / (open_id + '.complete.json')).exists():
            finish_writer(group, open_id, (group / (open_id + '.claim.json')).read_bytes())
        elif number == 2 and not (group / f'{3:032x}.claim.json').exists():
            append_writer(group, root, 3)

    inject(monkeypatch, at, change)
    for number in (1, 2):
        with pytest.raises(budget.ReadConflict):
            budget.shared_ledgers(entry, monitor=True)
    assert budget.shared_ledgers(entry, monitor=True) == budget.shared_ledgers(entry)


def test_reservation_published_after_old_ledger_is_counted(ledger_case, monkeypatch):
    entry, _, path, manifest = ledger_case
    original = records.registered_submission_paths

    def writing(*args, **kwargs):
        if not (path / '.submit-claim').exists():
            locks.claim(path / '.submit-claim')
            budget.reserve(entry, manifest, dict(cluster='batch', attempts={}))
            state.write(path, 'submitting')
            state.write(path, 'unknown')
        return original(*args, **kwargs)

    monkeypatch.setattr(records, 'registered_submission_paths', writing)
    with pytest.raises(budget.ReadConflict):
        budget.shared_ledgers(entry, monitor=True)
    live = budget.shared_ledgers(entry)
    assert budget.shared_unobserved_cores(entry, [], live) == manifest['cores']


def test_probe_error_retains_old_generation_and_one_failure(ledger_case, monkeypatch, identity):
    entry, group, _, _ = ledger_case
    fake = SlurmFake(entry)
    Clock(monkeypatch)
    schedule = monitor.Sampling(30)
    fake.queue = Result(stdout='798|other|fixture|PENDING|4|00:01|fixture\n')
    first = monitor.sample(entry, fake, 30, schedule=schedule)
    assert first['ok']
    fake.calls.clear()
    fake.queue = Result(255)
    history = monitor.cache_dir(entry) / 'history.jsonl'
    value = monitor.sample(entry, fake, 30, schedule=schedule)
    assert not value['ok'] and value['last_ok_at'] == first['last_ok_at']
    assert value['own']['jobs'] == first['own']['jobs']
    assert value['sampling']['consecutive_failures'] == 1 and len(history.read_text().splitlines()) == 2
    assert fake.operations() == ['monitor_probes']
    fake.queue = Result()
    (group / f'{9:032x}.claim.json').write_bytes(b'{{')
    assert monitor.sample(entry, fake, 30, schedule=schedule)['sampling']['consecutive_failures'] == 0
    with pytest.raises(ValueError):
        budget.shared_ledgers(entry)


@pytest.mark.parametrize('damage', [
    'timestamp', 'orphan', 'wrong_root', 'bad_pair', 'rewrite', 'rename',
    'delete', 'linked', 'release', 'permissions', 'replace_group', 'broken_json'])
def test_append_must_be_the_only_change(ledger_case, monkeypatch, damage, tmp_path):
    entry, group, path, _ = ledger_case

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
    with pytest.raises(ValueError) as error:
        budget.shared_ledgers(entry, monitor=True)
    assert not isinstance(error.value, budget.ReadConflict)


@pytest.mark.parametrize('change', [
    'stable', 'same', 'unrelated', 'bad_hash', 'bad_ledger', 'wrong_entry', 'in_place',
    'tampered_input', 'replaced_parent', 'not_monitor', 'rewritten_old', 'invalid_mode'])
def test_missing_reservation_never_waits_for_repair(ledger_case, monkeypatch, change, tmp_path):
    entry, _, path, manifest = ledger_case
    original = records.registered_submission_paths
    ledger = budget.ledger_path(entry)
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
    with autonomy.manual_write_guard(entry, 'water', action='submit', attempt_ids=[path.name]):
        if change == 'not_monitor':
            with pytest.raises(ValueError, match='claimed Attempt missing'):
                budget.shared_ledgers(entry)
        else:
            with pytest.raises(ValueError) as error:
                budget.shared_ledgers(entry, monitor=True)
            assert not isinstance(error.value, budget.ReadConflict)
    assert written == [ledger.read_bytes()]


def test_overtaken_inventory_is_not_a_deletion(shared, tmp_path, identity, monkeypatch):
    path, _ = prepare(shared, tmp_path)
    group = writers_for(path.parent.parent)
    append_writer(group, path.parent.parent, 0, action='prepare')
    entries = [config.select_cluster(shared, name) for name in ('batch', 'trial')]
    for entry in entries:
        budget.write(entry, dict(cluster=entry['_cluster'], attempts={}))
    records.registered_submission_paths(shared)
    stamp, results = records._writer_group_stamp, []

    def pause_after_inventory(fd):
        old = stamp(fd)
        if not results:
            results.append(None)
            append_writer(group, path.parent.parent, 1)
            with ThreadPoolExecutor(1) as pool:
                results[0] = pool.submit(budget.shared_ledgers, entries[1], monitor=True).result(timeout=10)
        return old

    monkeypatch.setattr(records, '_writer_group_stamp', pause_after_inventory)
    with pytest.raises(budget.ReadConflict):
        budget.shared_ledgers(entries[0], monitor=True)
    assert results == [budget.shared_ledgers(entries[0], monitor=True)]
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
    calls = []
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
        inject(patch, 'verify', append)
        result = monitor.sample(entry, fake, 30)
        assert result['ok'] and calls == []
        for _ in range(2):
            with pytest.raises(budget.ReadConflict):
                budget.shared_ledgers(entry, monitor=True)
        budget.shared_ledgers(entry, monitor=True)
    assert calls == ['batch', 'batch', 'trial', 'batch', 'trial']
    assert result['own']['committed_cap'] == 32 and result['own']['max_queued_cores'] == 12
    assert result['own']['cores_running'] == 8 and result['own']['cores_queued'] == 10
    assert fake.operations() == ['monitor_probes']
    assert not any(w['kind'] == 'over-cap' for w in result['warnings'])
    live = budget.shared_ledgers(entry)
    assert live == budget.shared_ledgers(entry, full=True)
    assert budget.shared_unobserved_cores(entry, [{'job_id': '123', 'name': placed['attempt_id']}], live) == 16
    with pytest.raises(ValueError, match='identity mismatch'):
        budget.shared_unobserved_cores(entry, [{'job_id': '123', 'name': 'foreign'}], live)


@pytest.mark.parametrize('encoding', ['utf-8-sig', 'utf-16', 'utf-32'])
def test_budget_rejects_other_encodings_without_blocking_monitor(ledger_case, identity, encoding):
    entry, *_ = ledger_case
    path = budget.ledger_path(entry)
    raw = path.read_text().encode(encoding)
    path.write_bytes(raw)
    for guarded in (False, True):
        with pytest.raises(ValueError):
            budget.read(entry, monitor=guarded)
    assert monitor.sample(entry, SlurmFake(entry), 30)['ok']
    assert path.read_bytes() == raw
