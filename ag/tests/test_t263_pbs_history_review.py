"""Synthetic closed history, ephemeral HOME and fake scheduler only."""
from datetime import datetime
from pathlib import Path
import os
import sys
import time

import pytest

from ag import _autonomy_store as disk, _pbs_legacy_directories as legacy
from ag import autonomy_submission as records, pbs_history_review as review, pbs_retirement as retire
from test_core import cfg  # noqa: F401
from test_pbs_retirement import EMPTY, historical  # noqa: F401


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


@pytest.fixture
def expired(cfg, historical, monkeypatch):
    root, key, bucket, account, anchor = historical
    status = next(root.glob('attempts/*/status.json'))
    data = disk.decode(status.read_bytes())
    data['exit_status'] = 0
    status.write_bytes(disk.encode(data))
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
def older_sibling(cfg, monkeypatch, tmp_path):
    # Run this fixture before the synthetic remount in historical. Use an
    # independent study and job on the same original mount.
    from ag import approval, attempt, config, state, study, submit
    from ag.transport import Result
    from test_core import Fake, INPUT
    monkeypatch.setattr(config, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    source = tmp_path / 'second.gjf'
    source.write_text(INPUT)
    name = 'second-water'
    study.init(cfg, name)
    entry = attempt.prepare(cfg, method_basis='Synthetic', study_name=name, template='gaussian',
                            input_path=source, tier='simple', walltime='00:30:00', label='sp')
    job = entry['attempt_id']
    auth = approval.create(cfg, name, [job], 'Synthetic')
    account = Fake(cfg)
    account.qsub = Result(0, '456.fixture\n')
    submit.submit(cfg, [job], account, approval_id=auth['id'])
    path = attempt.find(cfg, job)
    state.write(path, 'finished', exit_status=0)
    return path, auth['id']


def test_second_study_rechecks_writer_windows_and_duplicate_ownership(cfg, older_sibling, expired, monkeypatch):
    from ag import _study_directory
    folder, auth = older_sibling
    root, key, _, _, _ = expired
    leaf = folder.parent.parent
    attr = _study_directory._attributes

    def sibling_attributes(fd, *args):
        if os.fstat(fd).st_ino == leaf.stat().st_ino and args[-1] == 'qqQqq':
            return (1, 2, root.parent.stat().st_ino, 1, 2)
        return attr(fd, *args)

    monkeypatch.setattr(_study_directory, '_attributes', sibling_attributes)
    # The full review must reject an omission from the index. Exercise the
    # independent group reads directly, without constructing replacement hints
    # for a live retirement or changing an existing receipt.
    with records._capture_reads() as reads:
        history = legacy.LegacyDirectories(reads, retirement=retire.Verifier(cfg, offline=True))
        history._directory_entry(root.parent, root=True)
        live = records.study_identity(leaf, apfs=True)
        bucket = Path.home() / '.config/ag/manual-writers' / live['study_key']
        originals = [leaf, *bucket.iterdir(), folder / 'submission.json', leaf / 'approvals' / (auth + '.used')]
        cutoff = time.time_ns()
        old = live['study_device'] - 1
        with pytest.raises(ValueError, match='unindexed'):
            review._pairs(history, leaf, live, old, cutoff)
        history.lookup.update({review._key(p): [i + 200] for i, p in enumerate(originals)})
        _, windows, snaps, _, _ = review._pairs(history, leaf, live, old, cutoff)
        assert review._jobs(history, leaf, windows, snaps, {}) == [[folder.name, 'finished', '456.fixture']]
        with pytest.raises(ValueError, match='duplicate ownership'):
            review._jobs(history, leaf, windows, snaps, {folder.name: 'abc'})
        with pytest.raises(ValueError, match='writer window'):
            review._jobs(history, leaf, {folder.name: [(0, 1)]}, snaps, {})
        history.lookup.pop(review._key(folder / 'submission.json'))
        with pytest.raises(ValueError, match='Unindexed'):
            review._jobs(history, leaf, windows, snaps, {})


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
