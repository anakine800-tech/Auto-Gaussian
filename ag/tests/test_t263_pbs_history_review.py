"""Synthetic closed history, ephemeral HOME and fake scheduler only."""
import ctypes as ct
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import os
import sys
import time

import pytest

from ag import _autonomy_store as disk, _pbs_legacy_directories as legacy, _pbs_legacy_events as events
from ag import _study_directory, config, pbs_legacy_index as indexer, state
from ag import autonomy_submission as records, pbs_history_review as review, pbs_retirement as retire
from test_core import cfg  # noqa: F401
from test_pbs_retirement import EMPTY, historical  # noqa: F401
from test_slurm import multi  # noqa: F401


@pytest.fixture(autouse=True)
def separate_synthetic_writes(monkeypatch):
    # Some Linux CI filesystems advance ctime in ticks. Separate the fake
    # writer boundaries from disk publication rather than relaxing a check.
    if sys.platform == 'darwin':
        return
    original = disk.Store.exclusive

    def publish(self, name, data, **kw):
        if name.endswith(('.claim.json', '.complete.json')) or retire._hex(name.removesuffix('.json')):
            time.sleep(0.025)
        return original(self, name, data, **kw)

    monkeypatch.setattr(disk.Store, 'exclusive', publish)


def _finish(folder, job, variant='ok'):
    # Match the independent Account fixture's ag-exit.json.
    stamp = '2001-01-01T00:01:00Z'
    end = dict(PBS_JOBID=job, returncode=0, finished_at=stamp)
    details = dict(completion_source='ag-exit.json', receipts={'exit': end}, exit_status=0,
                   observation=dict(job_id=job), scheduler_observed_at=time.time())
    if variant == 'wrong-job':
        end['PBS_JOBID'] = '999.fixture'
    elif variant == 'wrong-code':
        end['returncode'] = 1
    elif variant == 'bad-exit':
        details['exit_status'] = '0'
    elif variant == 'boolean':
        end['returncode'] = False
    elif variant == 'wrong-observation':
        details['observation']['job_id'] = '999.fixture'
    elif variant == 'missing-exit':
        details['receipts'] = {}
    elif variant == 'retired-conflict':
        end['returncode'] = details['exit_status'] = 1
    elif variant == 'active':
        details['scheduler_state'] = 'R'
    elif variant == 'wrong-start':
        details['receipts']['start'] = dict(PBS_JOBID='999.fixture', started_at=stamp)
    elif variant in ('start-time', 'end-time', 'disjoint', 'equivalent'):
        start = '2001-01-01T00:00:00Z'
        if variant == 'equivalent':
            start, end['finished_at'] = '2001-01-01T08:00:00+08:00', '2001-01-01T08:01:00+08:00'
        if variant == 'start-time':
            start = '2001-01-01T00:00:01Z'
        if variant in ('end-time', 'disjoint'):
            end['finished_at'] = '2001-01-01T00:03:00Z'
        if variant == 'disjoint':
            start = '2001-01-01T00:02:00Z'
        details['receipts']['start'] = dict(PBS_JOBID=job, started_at=start)
    elif variant in ('before-claim', 'after-write', 'disagree'):
        observed = details['scheduler_observed_at']
        if variant == 'before-claim':
            observed -= 86400
        if variant == 'after-write':
            observed += 1
        details['scheduler_observed_at'] = observed
        details['observation']['at'] = observed - 1 if variant == 'disagree' else observed
    if sys.platform != 'darwin':
        time.sleep(.025)  # Keep the simulated observation before the next filesystem tick.
    state.write(folder, 'finished', **details)
    if variant == 'journal':
        journal = folder.parent.parent / 'journal.jsonl'
        journal.write_bytes(b''.join(line for line in journal.read_bytes().splitlines(keepends=True)
                                     if disk.decode(line)['result'] != 'finished'))


def _sibling_entries(folder, auth, monkeypatch):
    leaf = folder.parent.parent
    attr = _study_directory._attributes

    def sibling_attributes(fd, *args):
        if os.fstat(fd).st_ino == leaf.stat().st_ino and args[-1] == 'qqQqq':
            return (1, 2, leaf.parent.stat().st_ino, 1, 2)
        return attr(fd, *args)

    monkeypatch.setattr(_study_directory, '_attributes', sibling_attributes)
    bucket = review._base() / 'manual-writers' / review._key(leaf)
    return [leaf, *sorted(bucket.iterdir()), folder / 'submission.json', leaf / 'approvals' / (auth + '.used')]


@pytest.fixture
def expired(cfg, historical, monkeypatch, request, tmp_path):
    root, key, bucket, account, anchor = historical
    variant = getattr(request, 'param', 'ok')
    _finish(next(root.glob('attempts/*/status.json')).parent, '123.fixture', variant)
    monkeypatch.setattr(events, 'event_store_uuid', lambda dev: 'a' * 32)
    monkeypatch.setattr(review, '_birth_ns', lambda fd: os.fstat(fd).st_ctime_ns)
    if variant != 'legacy':
        # The shared fixture supplies unbound hints. Model a distinct, fresh
        # installation before the synthetic retirement, never sign an old file.
        index = review._base() / 'pbs-legacy-event-index.json'
        raw = index.rename(tmp_path / 'old-hints').read_bytes()
        if variant == 'cohort':
            folder, auth = request.getfixturevalue('older_sibling')
            data = disk.decode(raw)
            for pos, item in enumerate(_sibling_entries(folder, auth, monkeypatch), 200):
                data['events'][review._key(item)] = [pos]
            raw = disk.encode(data)
        origin = indexer._origin(root.parent)
        with records._machine_directory() as store:
            store.exclusive(index.name, raw, before_sync=lambda fd: _study_directory.bind_new(fd, raw, origin))
    proposal = retire.review(cfg, key, EMPTY)
    retire.review(cfg, key, EMPTY, seal=proposal['proposal_sha256'], quote='Synthetic anchor')
    original = legacy._DarwinEvents
    deadline = time.time() + 2
    monkeypatch.setattr(review, 'datetime', type('Future', (), {
        'now': staticmethod(lambda tz: datetime.fromtimestamp(deadline + 2, tz))}))

    class Expired(original):
        def get_id(self, device, when):
            return 0 if when < deadline else 8888

        def read_ids(self, *args, **kwargs):
            return []

    monkeypatch.setattr(legacy, '_DarwinEvents', Expired)
    return root, key, bucket, anchor, account


def seal(cfg, key):
    preview = review.review(cfg, key)
    assert preview['action_permitted'] is False and not preview['sealed']
    return review.review(cfg, key, seal=preview['proposal_sha256'], quote='Synthetic exact review')


def test_new_receipt_does_not_touch_originals_or_replace_census(cfg, expired):
    root, key, bucket, anchor, account = expired
    before = {p: p.read_bytes() for p in [anchor, *bucket.iterdir()]}
    missing = retire.Verifier(cfg, offline=True)
    with pytest.raises(ValueError, match='Original PBS history'):
        records.read_pbs_reservations(cfg, retirement=missing)
    result = seal(cfg, key)
    assert result['sealed'] and not result['action_permitted']
    assert result['proposal']['groups'][0]['pairs'] > 0
    assert all(p.read_bytes() == data for p, data in before.items())
    with pytest.raises(ValueError, match='fresh complete live census'):
        records.read_pbs_reservations(cfg, retirement=retire.Verifier(cfg))
    verifier = retire.live_verifier(cfg)
    assert not records.read_pbs_reservations(cfg, retirement=verifier)['placements']
    assert root.name in verifier.checked
    account.active[0]['job_id'] = '123.fixture'
    with pytest.raises(ValueError, match='live PBS job'):
        retire.live_verifier(cfg)
    with pytest.raises(FileExistsError):
        seal(cfg, key)


@pytest.mark.parametrize('case', ['empty-quote', 'wrong-digest', 'new-entry', 'missing-close',
                                  'broken-seal', 'changed-index', 'external-link', 'non-expiry'])
def test_cannot_publish_without_fresh_independent_evidence(cfg, expired, monkeypatch, tmp_path, case):
    root, key, bucket, anchor, _ = expired
    proof = review.review(cfg, key)['proposal_sha256']
    quote = 'Synthetic review'
    if case == 'empty-quote':
        quote = ' '
    if case == 'wrong-digest':
        proof = '1' * 64
    if case == 'new-entry':
        (root / 'changed').write_text('new')
    if case == 'missing-close':
        next(bucket.glob('*.complete.json')).unlink()
    if case == 'broken-seal':
        anchor.write_bytes(anchor.read_bytes() + b' ')
    if case == 'changed-index':
        index = Path.home() / '.config/ag/pbs-legacy-event-index.json'
        index.write_bytes(index.read_bytes() + b' ')
    if case == 'external-link':
        os.link(root / 'study.md', tmp_path / 'external')
    if case == 'non-expiry':
        monkeypatch.setattr(legacy._DarwinEvents, 'get_id', lambda *a: 9)
    with pytest.raises((ValueError, OSError)):
        review.review(cfg, key, seal=proof, quote=quote)
    assert not (Path.home() / '.config/ag' / review.REGISTRY).exists()


@pytest.mark.parametrize('case', ['copied-proof', 'moved-leaf', 'new-file', 'replaced-writer',
                                  'unknown', 'index-deleted', 'moved-root', 'missing-review'])
def test_recheck_every_read(cfg, expired, case, tmp_path):
    root, key, bucket, anchor, account = expired
    seal(cfg, key)
    folder = Path.home() / '.config/ag'
    receipt = next((folder / review.REGISTRY).glob('*.json'))
    if case == 'copied-proof':
        prior = receipt.rename(tmp_path / 'saved-proof')
        receipt.write_bytes(prior.read_bytes())
    if case == 'moved-leaf':
        root.rename(root.with_name('gone'))
        root.mkdir()
    if case == 'moved-root':
        root.parent.rename(root.parent.with_name('old-root'))
        root.mkdir(parents=True)
    if case == 'new-file':
        (root / 'changed').write_text('new')
    if case == 'replaced-writer':
        original = next(bucket.glob('*.claim.json'))
        original.write_bytes(original.read_bytes())
    if case == 'unknown':
        path = next(root.glob('attempts/*/status.json'))
        path.write_bytes(disk.encode(dict(state='unknown', job_id=None)))
    if case == 'index-deleted':
        (folder / 'pbs-legacy-event-index.json').unlink()
    if case == 'missing-review':
        receipt.unlink()
    with pytest.raises((ValueError, OSError, KeyError)):
        records.read_pbs_reservations(cfg, retirement=retire.Verifier(cfg, offline=True))


@pytest.fixture
def older_sibling(cfg, monkeypatch, tmp_path, request):
    # Run this fixture before the synthetic remount in historical. Use an
    # independent study and job on the same original mount.
    from ag import approval, attempt, study, submit
    from ag.transport import Result
    from test_core import Fake, INPUT
    monkeypatch.setattr(config, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    source = tmp_path / 'second.gjf'
    source.write_text(INPUT)
    entry, number = getattr(request, 'param', ('default', '456.fixture'))
    if entry != 'default':
        default = {k: v for k, v in cfg.items() if k not in ('local', '_config_dir')}
        cfg['clusters'] = {'default': default, entry: deepcopy(default)}
    name = 'second-water'
    study.init(cfg, name)
    prepared = attempt.prepare(cfg, method_basis='Synthetic', study_name=name, template='gaussian',
                               input_path=source, tier='simple', walltime='00:30:00', label='sp', cluster=entry)
    job = prepared['attempt_id']
    auth = approval.create(cfg, name, [job], 'Synthetic')
    account = Fake(config.select_cluster(cfg, entry))
    account.qsub = Result(0, number + '\n')
    submit.submit(cfg, [job], account, approval_id=auth['id'])
    path = attempt.find(cfg, job)
    _finish(path, number)
    return path, auth['id']


def test_second_study_rechecks_writer_windows_and_duplicate_ownership(cfg, older_sibling, expired, monkeypatch):
    folder, auth = older_sibling
    root, key, _, _, _ = expired
    leaf = folder.parent.parent
    originals = _sibling_entries(folder, auth, monkeypatch)
    # The full review must reject an omission from the index. Exercise the
    # independent group reads directly, without constructing replacement hints
    # for a live retirement or changing an existing receipt.
    with records._capture_reads() as reads:
        history = legacy.LegacyDirectories(reads, retirement=retire.Verifier(cfg, offline=True))
        history._directory_entry(root.parent, root=True)
        live = records.study_identity(leaf, apfs=True)
        cutoff = time.time_ns()
        old = live['study_device'] - 1
        with pytest.raises(ValueError, match='unindexed'):
            review._pairs(history, leaf, live, old, cutoff)
        history.lookup.update({review._key(p): [i + 200] for i, p in enumerate(originals)})
        _, windows, snaps, _, _ = review._pairs(history, leaf, live, old, cutoff)
        jobs = review._jobs(history, leaf, windows, snaps, {}, cutoff)
        assert len(jobs) == 1 and jobs[0]['attempt'] == folder.name and jobs[0]['state'] == 'finished'
        assert jobs[0]['binding']['job_id'] == '456.fixture'
        with pytest.raises(ValueError, match='duplicate ownership'):
            review._jobs(history, leaf, windows, snaps, {folder.name: 'abc'}, cutoff)
        with pytest.raises(ValueError, match='writer window'):
            review._jobs(history, leaf, {folder.name: [(0, 1)]}, snaps, {}, cutoff)
        history.lookup.pop(review._key(folder / 'submission.json'))
        with pytest.raises(ValueError, match='Unindexed'):
            review._jobs(history, leaf, windows, snaps, {}, cutoff)


def test_service_outage_fails_closed(cfg, expired, monkeypatch):
    root, key, _, _, _ = expired
    monkeypatch.setattr(legacy._DarwinEvents, 'get_id', lambda *a: 0)
    with pytest.raises(ValueError, match='event service'):
        review.review(cfg, key)


def test_uncovered_path_cannot_be_dropped(cfg, expired):
    _, key, _, _, _ = expired
    with records._capture_reads() as reads:
        history = legacy.LegacyDirectories(reads, retirement=retire.Verifier(cfg, offline=True))
        root = Path(cfg['local']['studies_root'])
        history._directory_entry(root, root=True)
        history.lookup['a' * 64] = [998]
        with pytest.raises(ValueError, match='historical index'):
            review._assemble(history, root, key)


@pytest.mark.parametrize('change', ['missing', 'owner', 'active', 'lease', 'extra', None])
def test_owned_history_requires_exact_closed_consumption(tmp_path, monkeypatch, change):
    from types import SimpleNamespace
    from hashlib import sha256
    base = tmp_path / 'old-records'
    leaf = tmp_path / 'sibling'
    leaf.mkdir()
    monkeypatch.setattr(review, '_base', lambda: base)
    live = dict(study_key='8' * 64, study_inode=leaf.stat().st_ino, study_device=leaf.stat().st_dev)
    old = live['study_device'] + 7
    name = 'sibling-001-sp'
    key = 'ownership_sha256'
    lookup = {}
    saved = dict(live, study_device=old, attempt_id=name)
    for kind in ('autonomy-studies', 'autonomy-reservations'):
        folder = base / kind
        folder.mkdir(parents=True)
        if kind == 'autonomy-reservations' and change == 'missing':
            continue
        item = folder / 'record.json'
        item.write_bytes(disk.encode(saved))
        lookup[review._key(item)] = [123]
    digest = sha256(disk.encode(saved)).hexdigest()
    consumption = {name: {key: '1' * 64 if change == 'owner' else digest}}
    if change == 'extra':
        consumption['sibling-002-sp'] = {key: digest}
    state = dict(submissions=consumption, phase='active' if change == 'active' else 'ended',
                 lease='held' if change == 'lease' else None)
    # Isolate the reverse-check from the ordinary journal replay.
    monkeypatch.setattr(records, '_load_state', lambda *a, **kw: state)
    with records._capture_reads() as reads:
        history = SimpleNamespace(reads=reads, lookup=lookup, _needs_recovery=lambda *a: True,
                                  _publication_records=lambda *a: None)
        if change:
            with pytest.raises(ValueError, match='not closed'):
                review._owned(history, leaf, live, old, time.time_ns())
        else:
            sources, bound = review._owned(history, leaf, live, old, time.time_ns())
            assert bound == {name: digest} and len(sources) == 2


@pytest.mark.parametrize('expired', ['wrong-job', 'wrong-code', 'wrong-observation', 'boolean',
                                     'bad-exit', 'missing-exit', 'journal', 'retired-conflict',
                                     'active', 'wrong-start', 'legacy'], indirect=True)
def test_contradictory_or_incomplete_history_never_reaches_approval(cfg, expired):
    _, key, _, _, _ = expired
    index = review._base() / 'pbs-legacy-event-index.json'
    before = records._file_metadata(index)
    with pytest.raises(ValueError):
        review.review(cfg, key)
    assert records._file_metadata(index) == before
    assert not (review._base() / review.REGISTRY).exists()


@pytest.mark.parametrize('replacement', [False, True])
def test_touching_anchor_cannot_extend_sealed_time(cfg, expired, replacement):
    _, key, _, anchor, _ = expired
    index = review._base() / 'pbs-legacy-event-index.json'
    time.sleep(.03)
    if replacement:
        new = index.with_suffix('.new')
        new.write_bytes(index.read_bytes())
        os.replace(new, index)
    else:
        os.utime(index, None)
    time.sleep(.03)
    os.utime(anchor, None)
    assert index.stat().st_ctime_ns < anchor.stat().st_ctime_ns
    with pytest.raises(ValueError, match='Historical evidence|newer historical index'):
        review.review(cfg, key)


@pytest.mark.parametrize('case', ['missing', 'replaced', 'regressed', 'sentinel'])
def test_event_store_and_all_indexed_counters_must_match(cfg, expired, monkeypatch, case):
    _, key, _, _, _ = expired
    if case in ('missing', 'replaced'):
        monkeypatch.setattr(events, 'event_store_uuid', lambda dev: None if case == 'missing' else 'b' * 32)
    else:
        # A current ID above the root event (10), but before later writes, is invalid too.
        previous = legacy._DarwinEvents.get_id
        monkeypatch.setattr(legacy._DarwinEvents, 'get_id',
                            lambda *args: (15 if case == 'regressed' else 2**64 - 1) if previous(*args) else 0)
    with pytest.raises(ValueError, match='event database|event service'):
        review.review(cfg, key)


def test_event_store_replaced_during_time_lookup(cfg, expired, monkeypatch):
    _, key, _, _, _ = expired
    original = legacy._DarwinEvents.get_id

    def changed(self, dev, when):
        monkeypatch.setattr(events, 'event_store_uuid', lambda _: 'b' * 32)
        return original(self, dev, when)

    monkeypatch.setattr(legacy._DarwinEvents, 'get_id', changed)
    with pytest.raises(ValueError, match='event database changed during'):
        review.review(cfg, key)


@pytest.mark.parametrize('expired', ['legacy'], indirect=True)
def test_same_index_bytes_never_upgrade_an_unbound_file(cfg, expired):
    root, key, _, _, _ = expired
    index = review._base() / 'pbs-legacy-event-index.json'
    before = records._file_metadata(index)
    with records._machine_directory() as store:
        indexer._install(store, index.read_bytes(), root.parent, indexer._origin(root.parent))
    assert records._file_metadata(index) == before
    with pytest.raises(ValueError, match='Unverified historical index'):
        review.review(cfg, key)


@pytest.mark.parametrize('when', ['before', 'after', 'interrupted'])
def test_publication_gap_keeps_receipt_and_refuses_success(cfg, expired, monkeypatch, when):
    root, key, _, _, _ = expired
    digest = review.review(cfg, key)['proposal_sha256']
    publish = records._publish_study_record
    changed = root / 'addition'

    def mutate(*args):
        if when == 'before':
            changed.touch()
        publish(*args)
        if when == 'after':
            changed.touch()
        if when == 'interrupted':
            raise OSError('Synthetic interruption after exclusive publication')

    monkeypatch.setattr(records, '_publish_study_record', mutate)
    with pytest.raises(ValueError, match='publication unverified'):
        review.review(cfg, key, seal=digest, quote='Synthetic')
    receipt = review._base() / review.REGISTRY / (review._key(root.parent) + '.json')
    original = receipt.read_bytes()
    if when != 'interrupted':
        with pytest.raises(ValueError):
            records.read_pbs_reservations(cfg, retirement=retire.Verifier(cfg, offline=True))
    assert receipt.read_bytes() == original


@pytest.mark.parametrize('variant', ['absent', 'exact', 'file-id', 'other-path', 'decode', 'number',
                                     'no-path', 'no-id', 'dropped'])
def test_indexed_callback_rejects_conflict_before_reporting_absence(variant):
    class Stream(events._DarwinEvents):
        mode = 1

        def __init__(self):
            pass

        def string(self, _, key, encoding):
            return 1 if key == b'path' else 2

        def array(self, *args):
            return 1

        def at(self, *args):
            return 1

        def value(self, row, key):
            return None if (key == 1 and variant == 'no-path') or (key == 2 and variant == 'no-id') else key

        def convert(self, name, data, *args):
            data.value = b'other' if variant == 'other-path' else b'root'
            return variant != 'decode'

        def number(self, name, kind, result):
            ct.cast(result, ct.POINTER(ct.c_int64))[0] = 7 if variant != 'file-id' else 8
            return variant != 'number'

        def release(self, *args):
            pass
        schedule = stop = invalidate = close = loop = release

        def open(self, _, callback, *args):
            self.callback = callback
            return 1

        def start(self, stream):
            return True

        def run(self, *args):
            flags = (ct.c_uint32 * 2)(2 if variant == 'dropped' else 0x100, 0x10)
            ids = (ct.c_uint64 * 2)(11 if variant == 'absent' else 10, 12)
            self.callback(None, None, 2, None, flags, ids)

    def check():
        return Stream().read_ids('root', 4, 9, 10, {'root': 7}, targets={('root', 10)})

    if variant == 'exact':
        assert check() == [('root', 10, 0x100)]
    elif variant == 'absent':
        assert check() == []
    else:
        with pytest.raises(ValueError, match='stream incomplete'):
            check()


@pytest.mark.parametrize('expired', ['cohort'], indirect=True)
@pytest.mark.parametrize('older_sibling', [('default', '123.fixture'), ('peer', '123.fixture'),
                                           ('peer', '123.other')], indirect=True)
def test_shared_account_job_scope(cfg, older_sibling, expired):
    folder, _ = older_sibling
    _, key, _, _, _ = expired
    if state.read(folder)['job_id'].endswith('123.fixture'):
        with pytest.raises(ValueError, match='Duplicate historical job ownership'):
            review.review(cfg, key)
        assert not (review._base() / review.REGISTRY).exists()
    else:
        groups = seal(cfg, key)['proposal']['groups']
        bindings = [job['binding'] for group in groups for job in group['jobs']]
        assert {b['server'] for b in bindings} == {'fixture', 'other'}
        assert len({b['account_sha256'] for b in bindings}) == 1


@pytest.mark.parametrize('expired,reason', [
    ('start-time', 'local start receipt'), ('end-time', 'local exit receipt'),
    ('disjoint', 'local exit receipt'), ('equivalent', None),
    ('before-claim', 'local dispatch'), ('after-write', 'local dispatch'),
    ('disagree', 'scheduler observation'),
], indirect=['expired'])
def test_local_clocks_and_same_source_receipts(cfg, expired, reason):
    _, key, _, _, _ = expired
    if reason is None:
        assert seal(cfg, key)['sealed']
        return
    with pytest.raises(ValueError, match=reason):
        review.review(cfg, key)
    assert not (review._base() / review.REGISTRY).exists()


@pytest.mark.parametrize('activity', [
    None, {'scheduler_residue': True}, {'scheduler_state': 'R'},
    {'observation': {'job_id': '789.fixture'}}, {'scheduler_observed_at': 1},
    {'receipts': {'start': {'job_id': '777'}}}, {'receipts': {'exit': {'returncode': 0}}},
])
def test_no_job_still_rejects_scheduler_evidence(multi, tmp_path, monkeypatch, activity):
    from ag import submit, transport
    from test_core import allow
    from test_slurm import prepare, SlurmFake
    allow(monkeypatch)
    monkeypatch.setattr(config, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    failed, _ = prepare(multi, tmp_path)
    fake = SlurmFake(config.select_cluster(multi, 'batch'))
    fake.fail = 'create_attempt'
    with pytest.raises(transport.TransportError):
        submit.submit(multi, [failed.name], fake)
    prepared, _ = prepare(multi, tmp_path, cluster='default', label='second')
    assert state.read(failed)['state'] == 'failed_presubmit'
    assert state.read(prepared)['state'] == 'prepared'
    limit = time.time_ns()
    windows = {failed.name: [(0, limit)]}

    def jobs():
        with records._capture_reads() as reads:
            return review._jobs(legacy.LegacyDirectories(reads), failed.parent.parent, windows, {}, {}, limit)

    if activity is None:
        assert jobs() == [dict(attempt=failed.name, state='failed_presubmit', binding=None)]
    else:
        for folder in (prepared, failed):
            target = folder / 'status.json'
            original = target.read_bytes()
            target.write_bytes(disk.encode(dict(disk.decode(original), **activity)))
            with pytest.raises(ValueError, match='Undispatched'):
                jobs()
            target.write_bytes(original)
    assert (failed / '.submit-claim').is_file() and not (prepared / '.submit-claim').exists()


@pytest.mark.parametrize('case', ['ok', 'absent', 'wrong-job', 'qualified', 'wrong-time',
                                  'wrong-start', 'wrong-exit', 'malformed'])
def test_slurm_file_evidence_must_agree_with_sacct(multi, tmp_path, monkeypatch, case):
    from test_slurm import submitted
    monkeypatch.setattr(config, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    folder, manifest, _ = submitted(multi, tmp_path, monkeypatch)
    record = disk.decode((folder / 'submission.json').read_bytes())
    assert record['job_id'] == 'batch:123'
    when = time.time()
    probe = dict(job_id='123', at=when)
    receipts = dict(start=dict(job_id='123', started_at='2001-01-01T00:00:00Z'),
                    exit=dict(job_id='123', returncode=0, finished_at='2001-01-01T00:01:00Z'))
    if case == 'absent':
        probe, receipts = None, dict(start=None, exit=None)
    elif case == 'wrong-job':
        probe['job_id'] = '999'
    elif case == 'qualified':
        probe['job_id'] = record['job_id']
    elif case == 'wrong-time':
        probe['at'] -= 1
    elif case == 'wrong-start':
        receipts['start']['job_id'] = '999'
    elif case == 'wrong-exit':
        receipts['exit']['job_id'] = '999'
    elif case == 'malformed':
        receipts['exit']['returncode'] = False
    if sys.platform != 'darwin':
        time.sleep(.025)
    status = state.write(folder, 'finished', scheduler='slurm', cluster='batch', scheduler_state='COMPLETED',
                         completion_source='sacct', exit_status=0, exit_code=0, exit_signal=0, elapsed='00:01:00',
                         allocated_cpus=8, scheduler_observed_at=when, observation=probe, receipts=receipts)
    args = (multi, folder, manifest, status, record, '123', None, None, time.time_ns())
    with records._capture_reads():
        if case in ('ok', 'absent'):
            assert review._terminal(*args)['job_id'] == '123'
        else:
            with pytest.raises(ValueError, match='observation|Slurm'):
                review._terminal(*args)


@pytest.mark.parametrize('expired', ['cohort'], indirect=True)
@pytest.mark.parametrize('phase', ['preview', 'publication', 'after-read', 'live'])
def test_event_generation_across_studies(cfg, older_sibling, expired, monkeypatch, phase):
    root, key, _, _, _ = expired
    receipt = review._base() / review.REGISTRY / (review._key(root.parent) + '.json')
    if phase == 'live':
        seal(cfg, key)
    digest = review.review(cfg, key)['proposal_sha256']
    query = legacy._DarwinEvents.read_ids
    original = records._read_pbs_account
    calls = []

    def rotate():
        monkeypatch.setattr(events, 'event_store_uuid', lambda _: 'b' * 32)

    def lookup(self, *args, **kwargs):
        if receipt.exists() or phase == 'preview':
            calls.append(kwargs['targets'])
            if len(calls) == 2 and phase != 'after-read':
                rotate()
        return query(self, *args, **kwargs)

    def read(*args, **kwargs):
        result = original(*args, **kwargs)
        if phase == 'after-read' and receipt.exists():
            rotate()
        return result

    monkeypatch.setattr(legacy._DarwinEvents, 'read_ids', lookup)
    monkeypatch.setattr(records, '_read_pbs_account', read)
    if phase == 'live':
        with pytest.raises(ValueError, match='changed between studies'):
            records.read_pbs_reservations(cfg, retirement=retire.Verifier(cfg, offline=True))
    elif phase == 'preview':
        with pytest.raises(ValueError, match='changed between studies'):
            review.review(cfg, key)
    else:
        with pytest.raises(ValueError, match='publication unverified') as exc:
            review.review(cfg, key, seal=digest, quote='Synthetic review')
        assert 'event database changed' in str(exc.value.__cause__)
    assert len(calls) == 2
    assert receipt.exists() == (phase != 'preview')


@pytest.mark.parametrize('phase', ['stable', 'cache', 'scan', 'files', 'missing'])
def test_closed_history_at_account_return(cfg, request, monkeypatch, phase):
    from ag import attempt, autonomy, node_targeting
    from ag.transport import Result
    from test_node_targeting import policy, queue_site

    # Only the cache case needs a second claim on the original mount.
    # Close a legacy registration before historical indexes the submit pair.
    with monkeypatch.context() as setup:
        if phase == 'cache':
            prepare = attempt.prepare

            def prepare_with_history(cfg, *, study_name, **kwargs):
                with autonomy.manual_write_guard(cfg, study_name, action='prepare'):
                    pass
                return prepare(cfg, study_name=study_name, **kwargs)

            setup.setattr(attempt, 'prepare', prepare_with_history)
        root, key, _, _, account = request.getfixturevalue('expired')
    seal(cfg, key)
    receipt = review._base() / review.REGISTRY / (review._key(root.parent) + '.json')
    original = receipt.read_bytes()
    match = legacy.LegacyDirectories.matches
    scan = records._scan_reservations
    read = records._read_pbs_account
    metadata = records._file_metadata
    changed = False

    def rotate():
        nonlocal changed
        if not changed:
            changed = True
            monkeypatch.setattr(events, 'event_store_uuid', lambda _: None if phase == 'missing' else 'b' * 32)

    def cached(self, path, record, *args):
        if self.closed_history is not None and (path, record['study_device']) in self.by_study:
            rotate()
        return match(self, path, record, *args)

    def scanning(*args, **kwargs):
        assert kwargs['pbs_dirs'].legacy.closed_history is not None
        rotate()
        return scan(*args, **kwargs)

    def recheck(path):
        rotate()
        return metadata(path)

    def after_scan(*args, **kwargs):
        result = read(*args, **kwargs)
        monkeypatch.setattr(records, '_file_metadata', recheck)
        return result

    if phase == 'cache':
        monkeypatch.setattr(legacy.LegacyDirectories, 'matches', cached)
    elif phase == 'scan':
        monkeypatch.setattr(records, '_scan_reservations', scanning)
    elif phase in ('files', 'missing'):
        monkeypatch.setattr(records, '_read_pbs_account', after_scan)

    current = config.select_cluster(cfg)
    current['node_targeting'] = policy()
    queue_site(current)
    queued = dict(account.active[0], job_state='Q')
    inventory = Result(stdout='AG_OWNER fixture\n' + queued['job_id'] + '\nAG_END\n')
    result = node_targeting.observe_occupied_account(
        current, [{'own_slots_consistent': True}], [queued], 'fixture', None,
        shared_account=True, response=inventory)
    assert receipt.read_bytes() == original
    if phase == 'stable':
        assert result['occupied_queue_account']['committed'] == 8
        assert 'occupied_queue_error' not in result
    else:
        assert changed
        assert 'occupied_queue_error' in result and 'occupied_queue_account' not in result
        assert result['occupied_queue_diagnostic']['reason'] == 'evidence_unverified'


def test_unexpired_account_does_not_require_review_origin(cfg, historical, monkeypatch):
    _, key, _, _, _ = historical
    proposal = retire.review(cfg, key, EMPTY)
    retire.review(cfg, key, EMPTY, seal=proposal['proposal_sha256'], quote='Synthetic anchor')
    monkeypatch.setattr(indexer, '_origin', lambda _: pytest.fail('No closed history used'))
    assert not records.read_pbs_reservations(cfg, retirement=retire.live_verifier(cfg))['placements']
