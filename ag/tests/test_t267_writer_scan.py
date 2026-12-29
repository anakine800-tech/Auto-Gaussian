"""Synthetic writer histories. Keep metadata walks and receipt verification in the counts."""
from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
from time import perf_counter

import pytest

from ag import _autonomy_store as disk, autonomy, autonomy_submission as records, cli, study
from ag.transport import Result
from test_core import Fake, cfg, job_text, prepared
from test_t254_workflow import _bind, _cli_fixture, _second


def writers_for(root):
    identity = records.study_identity(root)
    with records.machine_lock(), disk.manual_writers(identity['study_key'], create=True):
        pass
    return Path.home() / '.config/ag/manual-writers' / identity['study_key']


def append_writer(group, root, index, *, action='status', ids=None, end='complete', identity=None):
    writer = f'{index:032x}'
    claim = dict(schema='ag-manual-writer/2', writer_id=writer, study_path=str(root),
                 action=action, attempt_ids=ids or [], started_at=1,
                 **(identity or records.study_identity(root)))
    if action is None:
        del claim['action'], claim['attempt_ids']
        claim['schema'] = 'ag-manual-writer/1'
    raw = disk.encode(claim)
    (group / (writer + '.claim.json')).write_bytes(raw)
    if end:
        finish_writer(group, writer, raw, end)
    return writer


def finish_writer(group, writer, raw, end='complete'):
    fields = dict(finished_at=2) if end == 'complete' else dict(released_at=2, quote='reviewed')
    (group / f'{writer}.{end}.json').write_bytes(disk.encode(dict(
        schema=f'ag-manual-writer-{end}/1', writer_id=writer,
        claim_sha256=sha256(raw).hexdigest(), **fields)))


def measure(monkeypatch, group):
    counts = Counter()
    opening, receipt = disk.Store.open, records._read_file
    read, decode, stamp = disk.Store.read, disk.decode, records._writer_group_stamp
    verify, meta, lock = records._EvidenceReads.verify, records._file_metadata, records.machine_lock
    verifying = False

    def counted_open(self, name, *args, **kwargs):
        if name.endswith(('.claim.json', '.complete.json', '.release.json')):
            counts['open'] += 1
        return opening(self, name, *args, **kwargs)

    def counted_receipt(path):
        if path.parent == group:
            counts['file_receipt'] += 1
        return receipt(path)

    def counted_read(self, name):
        if name.endswith(('.claim.json', '.complete.json', '.release.json')):
            counts['body'] += 1
        return read(self, name)

    def counted_decode(raw):
        if isinstance(raw, bytes) and b'ag-manual-writer' in raw:
            counts['decode'] += 1
        return decode(raw)

    def counted_stamp(fd):
        result = stamp(fd)
        counts['verify_members' if verifying else 'scan_members'] += len(result[1])
        return result

    def counted_meta(path):
        if path.parent == group:
            counts['verify_stat' if verifying else 'read_stat'] += 1
        return meta(path)

    def counted_verify(*args, **kwargs):
        nonlocal verifying
        verifying = True
        try:
            return verify(*args, **kwargs)
        finally:
            verifying = False

    @contextmanager
    def counted_lock(*args, **kwargs):
        with lock(*args, **kwargs):
            start = perf_counter()
            try:
                yield
            finally:
                counts['lock_ms'] += round((perf_counter() - start) * 1000, 1)
                counts['locks'] += 1

    monkeypatch.setattr(disk.Store, 'open', counted_open)
    monkeypatch.setattr(records, '_read_file', counted_receipt)
    monkeypatch.setattr(disk.Store, 'read', counted_read)
    monkeypatch.setattr(disk, 'decode', counted_decode)
    monkeypatch.setattr(records, '_writer_group_stamp', counted_stamp)
    monkeypatch.setattr(records, '_file_metadata', counted_meta)
    monkeypatch.setattr(records._EvidenceReads, 'verify', counted_verify)
    monkeypatch.setattr(records, 'machine_lock', counted_lock)

    def run(label, operation):
        counts.clear()
        before = len(list(group.iterdir()))
        start = perf_counter()
        operation()
        counts['total_ms'] = round((perf_counter() - start) * 1000, 1)
        counts['added'] = len(list(group.iterdir())) - before
        print(label, dict(counts))
        return counts.copy()
    return run


def test_history_cost_including_final_verify(cfg, prepared, tmp_path, monkeypatch, capsys):
    first, fm = prepared
    second, sm = _second(cfg, tmp_path)
    _bind(first, fm, '123.fixture')
    _bind(second, sm, '124.fixture')
    root = first.parent.parent
    group = writers_for(root)
    identity = records.study_identity(root)
    for i in range(1000 - len(list(group.glob('*.complete.json')))):
        append_writer(group, root, i, identity=identity)
    assert len(list(group.iterdir())) == 2000
    records._WRITER_EVIDENCE.clear()
    run = measure(monkeypatch, group)

    def locate():
        return records.registered_submission_paths(cfg)

    fake = Fake(cfg)
    _cli_fixture(cfg, fake, monkeypatch)

    def observe(*paths):
        fake.calls.clear()
        extra = job_text(sm).replace('123.fixture', '124.fixture') if len(paths) > 1 else ''
        fake.job = Result(stdout=job_text(fm) + extra)
        assert cli.main(['status', *(p.name for p in paths), '--json']) == 0
        assert fake.operations() == ['status_probes']

    with capsys.disabled():
        cold = run('cold', locate)
        hot = run('hot', locate)
        append_writer(group, root, 1000, action='submit', ids=[first.name])

        def check_added():
            assert locate() == {first}

        added = run('append', check_added)
        guard = autonomy.manual_write_guard(cfg, root.name, action='status', attempt_ids=[first.name])
        enter = run('enter', guard.__enter__)
        leave = run('exit', lambda: guard.__exit__(None, None, None))
        monkeypatch.setattr(cli, 'print', lambda *a, **kw: None, raising=False)
        single = run('single', lambda: observe(first))
        batch = run('batch', lambda: observe(first, second))

    assert cold['decode'] >= 2000 and hot['decode'] <= 1
    assert added['body'] == added['decode'] <= 3
    assert added['verify_members'] == 2002
    assert enter['added'] == leave['added'] == 0 and leave['body'] <= 1
    assert single['body'] <= 5 and batch['body'] <= 12
    assert single['added'] == batch['added'] == 0
    assert not any(row['locks'] for row in (enter, leave, single, batch))


def pbs_inventory(group, root):
    binding = records._PbsDirectories()
    with records._capture_reads():
        with disk.manual_writers(group.name) as store:
            assert records._pbs_manual_study(store, group, group.name, binding, {},
                                             diagnostic_only=False) == root
        binding.verify()


def test_pbs_hot_and_incremental_keep_original_receipts(cfg, monkeypatch):
    study.init(cfg, 'demo')
    root = study.locate(cfg, 'demo')
    group = writers_for(root)
    identity = records.study_identity(root)
    for i in range(1000):
        append_writer(group, root, i, identity=identity)
    run = measure(monkeypatch, group)

    def scan():
        pbs_inventory(group, root)

    cold = run('pbs-cold', scan)
    hot = run('pbs-hot', scan)
    append_writer(group, root, 1000)
    extra = run('pbs-append', scan)
    assert cold['file_receipt'] == cold['body'] == 2001
    assert hot['open'] == hot['body'] == hot['verify_stat'] == 1
    assert extra['open'] == 4 and extra['file_receipt'] == extra['body'] == 3
    assert hot['verify_members'] == 2000 and extra['verify_members'] == 2002
    receipt = group / f'{990:032x}.complete.json'
    stamp = receipt.stat()
    receipt.write_bytes(receipt.read_bytes().replace(b'"finished_at":2', b'"finished_at":0'))
    os.utime(receipt, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    with pytest.raises(ValueError, match='completion does not match'):
        scan()


def test_pbs_seals_still_checked_on_cache_hit(cfg, monkeypatch):
    study.init(cfg, 'demo')
    root = study.locate(cfg, 'demo')
    group = writers_for(root)
    append_writer(group, root, 1)
    seal = records._study_directory
    monkeypatch.setattr(seal, 'matches_binding', lambda *args: True)
    pbs_inventory(group, root)
    monkeypatch.setattr(seal, 'matches_binding', lambda *args: False)
    with pytest.raises(ValueError, match='binding changed'):
        pbs_inventory(group, root)


@pytest.mark.parametrize('change', [
    'bad_hash', 'extra_release', 'hardlink', 'symlink', 'deleted_pair', 'edited', 'replaced', 'stray'])
def test_changed_pair_never_reuses_old_decoding(cfg, change, tmp_path):
    study.init(cfg, 'demo')
    root = study.locate(cfg, 'demo')
    group = writers_for(root)
    wid = append_writer(group, root, 1, action='submit', ids=['one'])
    claim, end = (group / f'{wid}.{kind}.json' for kind in ('claim', 'complete'))
    assert records.registered_submission_paths(cfg) == {root / 'attempts/one'}
    if change == 'bad_hash':
        end.write_bytes(disk.encode(dict(disk.decode(end.read_bytes()), claim_sha256='0' * 64)))
    elif change == 'extra_release':
        finish_writer(group, wid, claim.read_bytes(), 'release')
    elif change == 'hardlink':
        os.link(end, tmp_path / 'extra')
    elif change == 'symlink':
        claim.rename(tmp_path / 'copy')
        claim.symlink_to(tmp_path / 'copy')
    elif change == 'deleted_pair':
        claim.unlink()
        end.unlink()
    elif change == 'edited':
        before = claim.stat()
        claim.write_bytes(claim.read_bytes().replace(b'one', b'two'))
        os.utime(claim, ns=(before.st_atime_ns, before.st_mtime_ns))
    elif change == 'replaced':
        copy = tmp_path / 'copy'
        copy.write_bytes(end.read_bytes() + b' ')
        copy.replace(end)
    else:
        (group / 'unexpected').write_bytes(b'{}')
    append_writer(group, root, 2)
    for _ in range(2):
        with pytest.raises((OSError, ValueError)):
            records.registered_submission_paths(cfg)


def test_active_stale_release_legacy_and_mode_separation(cfg, prepared):
    first, _ = prepared
    root = first.parent.parent
    group = writers_for(root)
    append_writer(group, root, 1, action=None)
    released = append_writer(group, root, 2, end='release')
    assert records.registered_submission_paths(cfg) == {first}
    assert not records.registered_submission_paths(cfg, known={first.name})
    with autonomy.manual_write_guard(cfg, 'smoke', action='submit', attempt_ids=['two']):
        for _ in range(2):
            assert records.registered_submission_paths(cfg, writing_only=True) == {first.parent / 'two'}
    assert not records.registered_submission_paths(cfg, writing_only=True)
    stale = append_writer(group, root, 3, end=None)
    assert records.registered_submission_paths(cfg) == {first, first.parent / 'two'}
    with pytest.raises(ValueError, match='no live owner'):
        with autonomy.manual_write_guard(cfg, 'smoke', action='status'):
            pytest.fail('Admitted a stale writer')
    finish_writer(group, stale, (group / (stale + '.claim.json')).read_bytes())
    (group / (released + '.release.json')).write_bytes(b'{}')
    with pytest.raises(ValueError):
        records.registered_submission_paths(cfg)


@pytest.mark.parametrize('failure', [ValueError, KeyboardInterrupt])
def test_verified_pairs_published_only_after_final_check(cfg, monkeypatch, failure):
    study.init(cfg, 'demo')
    root = study.locate(cfg, 'demo')
    group = writers_for(root)
    append_writer(group, root, 1)
    records._WRITER_EVIDENCE.clear()
    with monkeypatch.context() as patch:
        def refuse(self):
            raise failure()
        patch.setattr(records._EvidenceReads, 'verify', refuse)
        with pytest.raises(failure):
            records.registered_submission_paths(cfg)
    assert not records._WRITER_EVIDENCE
    assert not records.registered_submission_paths(cfg)
    assert records._WRITER_EVIDENCE
