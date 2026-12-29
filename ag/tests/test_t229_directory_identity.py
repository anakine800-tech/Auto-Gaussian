"""Exercise original records through the PBS reader, with synthetic mount facts."""
from contextlib import contextmanager
from pathlib import Path

import pytest

from ag import autonomy, autonomy_submission as records, config, locks, overview, study
from test_autonomy_submission import install_owned, selector
from test_core import cfg, prepared
from test_t216_reservation_audit import snapshot


@contextmanager
def legacy_writer(cfg, root, action, *ids):
    """Reproduce a pre-T271d pair with the real claim, seal and completion writer."""
    with locks.study_operation(cfg, root.name) as opened:
        assert opened == root
        with autonomy._manual_writer(cfg, root.name, root, action, list(ids), prepare_cluster=None,
                                     review_attempt_ids=None, persistent=True) as writer:
            yield writer


def legacy_prepare(cfg, root):
    with autonomy.manual_write_guard(cfg, root.name, action='prepare'):
        pass


@pytest.fixture
def mounts(monkeypatch):
    # Only the simulated kernel values vary. Record production, encoding,
    # ownership digests, validation and the directory walk remain real.
    devices = {}
    digests = {}
    original = records.study_identity

    def identity(path, *, apfs=False):
        result = original(path)
        result['study_device'] += devices.get(Path(path), 0)
        digest = digests.get(Path(path), 'a' * 64)
        if apfs and digest is not None:
            result['apfs_directory_sha256'] = digest
        return result

    monkeypatch.setattr(records, 'study_identity', identity)
    monkeypatch.setattr(records._study_directory, 'apfs_object_digest', lambda fd, ino: f'{ino:064x}')
    monkeypatch.setattr(config, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    return devices, digests


@pytest.mark.parametrize('failure', [None, 'legacy', 'mixed', 'different-volume', 'missing-volume',
                                     'different-inode', 'redirect', 'scan-race'])
def test_two_historical_devices_require_every_original_claim(cfg, mounts, tmp_path, monkeypatch, failure):
    devices, digests = mounts
    roots = []
    for n, name in enumerate(('first', 'second'), start=1):
        root = Path(cfg['local']['studies_root']) / name
        study.init(cfg, name)
        if n == 2 and failure in ('legacy', 'mixed'):
            digests[root] = None
        devices[root] = n
        with autonomy.manual_write_guard(cfg, name, action='prepare'):
            pass
        if failure == 'mixed' and n == 2:
            digests[root] = 'a' * 64
            with autonomy.manual_write_guard(cfg, name, action='prepare'):
                pass
        devices[root] = 0
        roots.append(root)
    root = roots[-1]
    if failure == 'different-volume':
        digests[root] = 'b' * 64
    elif failure == 'missing-volume':
        digests[root] = None
    elif failure in ('different-inode', 'redirect'):
        root.rename(root.with_name('original'))
        if failure == 'redirect':
            root.symlink_to(root.with_name('original'), target_is_directory=True)
        else:
            study.init(cfg, root.name)
    elif failure == 'scan-race':
        enumerate_roots = records._study_paths
        def change(*args, **kwargs):
            result = enumerate_roots(*args, **kwargs)
            devices[root] += 1
            return result
        monkeypatch.setattr(records, '_study_paths', change)
    before = snapshot(Path.home())
    if failure is None:
        assert records.read_pbs_reservations(cfg)['placements'] == []
        with pytest.raises(ValueError, match='binding changed'):
            with autonomy.manual_write_guard(cfg, root.name, action='cancel'):
                pytest.fail('Historical directory was allowed to acquire a writer')
    else:
        with pytest.raises((OSError, ValueError)):
            records.read_pbs_reservations(cfg)
    assert snapshot(Path.home()) == before


def test_remounted_owned_reservation_keeps_exact_ownership(cfg, mounts, prepared, selector, monkeypatch):
    devices, digests = mounts
    path, _ = prepared
    root = path.parent.parent
    saved, current = install_owned(cfg, path, selector[0])
    # install_owned constructs the exact immutable evidence and consumption
    # state. Isolate the state loader just as the existing ownership tests do.
    monkeypatch.setattr(records, '_load_state', lambda *args, **kwargs: current)
    devices[root] = 1
    before = snapshot(Path.home())
    placement, = records.read_pbs_reservations(cfg)['placements']
    assert placement['record_sha256'] == saved['sha256'] and placement['cores'] == 8
    records._register_study(root)
    assert records._record_path(saved['record']) == path
    general, = records.read_reservations(cfg)['placements']
    assert general['record_sha256'] == saved['sha256'] and general['cores'] == 8
    with pytest.raises(ValueError, match='dispatch boundary'):
        records.verified_authorization(path, saved['authorization'])
    current['submissions'][path.name]['dispatch_started'] = {'at': 1002}
    assert records.verified_authorization(path, saved['authorization']) == saved['authorization']
    with pytest.raises(ValueError, match='exact reserved ownership'):
        records.verified_authorization(path, dict(saved['authorization'], round_id='other'))
    from ag import budget
    root_cfg = dict(cfg, clusters={'default': cfg, 'batch': dict(cfg, scheduler='slurm', partition='fixture')})
    batch = config.select_cluster(root_cfg, 'batch')
    ledger = dict(cluster='batch', attempts={})
    budget.write(batch, ledger)
    assert budget.read(batch) == ledger
    assert snapshot(Path.home()) == before


@pytest.mark.parametrize('target', ['autonomy-studies', 'autonomy-reservations'])
@pytest.mark.parametrize('damage', ['unsealed', 'copy', 'changed-volume', 'replaced-directory'])
def test_general_remount_requires_each_original(cfg, mounts, prepared, selector, tmp_path, monkeypatch, target, damage):
    devices, digests = mounts
    path, _ = prepared
    root = path.parent.parent
    publish = records._publish_study_record

    def publish_one(store, name, raw, location, identity):
        if damage == 'unsealed' and (target == 'autonomy-studies') == (name == identity['study_key'] + '.json'):
            store.exclusive(name, raw)
        else:
            publish(store, name, raw, location, identity)

    monkeypatch.setattr(records, '_publish_study_record', publish_one)
    saved, current = install_owned(cfg, path, selector[0])
    devices[root] = 1
    original, = (Path.home() / '.config/ag' / target).glob('*.json')
    if damage == 'copy':
        previous = original.rename(tmp_path / 'original')
        original.write_bytes(previous.read_bytes())
    elif damage == 'changed-volume':
        digests[root] = 'b' * 64
    elif damage == 'replaced-directory':
        root.rename(tmp_path / 'previous')
        study.init(cfg, root.name)
    before = snapshot(Path.home())
    with pytest.raises(ValueError, match='moved, copied or replaced'):
        records.read_reservations(cfg, states={str(root): current})
    if target == 'autonomy-studies':
        with pytest.raises(ValueError, match='directory identity changed'):
            records._register_study(root)
    else:
        with pytest.raises(ValueError, match='moved, copied or replaced'):
            records._record_path(saved['record'])
    assert snapshot(Path.home()) == before


def test_remounted_history_keeps_live_writer_and_blocks_start(cfg, mounts, prepared, monkeypatch):
    devices, _ = mounts
    path, _ = prepared
    root = path.parent.parent
    legacy_prepare(cfg, root)
    devices[root] = 1
    before = snapshot(Path.home())
    assert overview._study_summary(cfg, root, 0)['manual_writers'] == []
    assert [row['state'] for row in autonomy.manual_writers(cfg, root.name)['writers']] == ['completed']
    assert snapshot(Path.home()) == before
    with autonomy.manual_write_guard(cfg, root.name, action='status', attempt_ids=[path.name]):
        row = overview._study_summary(cfg, root, 0)
        assert row['operation_active'] and row['manual_writers'] == []
        with pytest.raises(ValueError, match='in-flight manual writer'):
            autonomy.initialize(cfg, root.name)
    assert snapshot(Path.home()) == before
    with legacy_writer(cfg, root, 'status', path.name) as owner:
        row = overview._study_summary(cfg, root, 0)
        active, = row['manual_writers']
        assert active['writer_id'] == owner['writer_id'] and active['state'] == 'active'
        with pytest.raises(ValueError, match='in-flight manual writer'):
            autonomy.initialize(cfg, root.name)
        with monkeypatch.context() as missing:
            missing.setattr(records._study_directory, 'matches_binding', lambda *_: None)
            row = overview._study_summary(cfg, root, 0)
            assert row['manual_writers'] == [active] and row['manual_writers_status'] == 'origin_unverified'
    assert autonomy.initialize(cfg, root.name)['state']['phase'] == 'ended'
    assert overview._study_summary(cfg, root, 0)['manual_writers'] == []


@pytest.mark.parametrize('damage', ['unsealed', 'missing-volume', 'wrong-volume', 'missing-completion',
                                     'edited', 'path', 'inode'])
def test_overview_never_clears_unverified_history(cfg, mounts, tmp_path, damage):
    from hashlib import sha256
    devices, digests = mounts
    study.init(cfg, 'original')
    root = study.locate(cfg, 'original')
    if damage == 'unsealed':
        digests[root] = None
    with autonomy.manual_write_guard(cfg, root.name, action='prepare') as writer:
        pass
    bucket = Path.home() / '.config/ag/manual-writers' / writer['study_key']
    claim, = bucket.glob('*.claim.json')
    receipt, = bucket.glob('*.complete.json')
    devices[root] = 1
    digests[root] = 'b' * 64 if damage == 'wrong-volume' else 'a' * 64
    if damage == 'missing-volume':
        digests[root] = None
    elif damage == 'missing-completion':
        receipt.unlink()
    elif damage in ('edited', 'path'):
        value = autonomy.disk.decode(claim.read_bytes())
        if damage == 'path':
            value['study_path'] = str(root.with_name('other'))
        else:
            value['started_at'] -= 1
        raw = autonomy.disk.encode(value)
        claim.write_bytes(raw)
        completion = autonomy.disk.decode(receipt.read_bytes())
        receipt.write_bytes(autonomy.disk.encode(dict(completion, claim_sha256=sha256(raw).hexdigest())))
    elif damage == 'inode':
        root.rename(tmp_path / 'previous')
        study.init(cfg, root.name)

    before = snapshot(Path.home())
    row, = overview.summarize(cfg, root.name)['studies']
    assert row['study_id'] == root.name and row['phase'] == 'manual' and row['manual_writers'] is None
    if damage in ('unsealed', 'missing-volume'):
        assert row['manual_writers_status'] == 'origin_unverified'
        item, = autonomy.manual_writers(cfg, root.name)['writers']
        assert item['state'] == 'origin_unverified' and 'finished_at' in item
    else:
        assert row['manual_writers_status'] == 'invalid_evidence'
    with pytest.raises(ValueError, match='binding changed|directory seal'):
        autonomy.initialize(cfg, root.name)
    assert snapshot(Path.home()) == before and not (root / 'autonomy').exists()


@pytest.mark.parametrize('mutation', ['sibling', 'attempt', 'claim', 'status', 'writer-bytes'])
def test_pbs_rechecks_all_members_and_accounting_reads(cfg, prepared, selector, monkeypatch, mutation):
    path, _ = prepared
    legacy_prepare(cfg, path.parent.parent)
    scan = records._manual_accounting

    def classify(*args, **kwargs):
        result = scan(*args, **kwargs)
        if mutation == 'sibling':
            study.init(cfg, 'arriving')
        elif mutation == 'attempt':
            (path.parent / 'arriving').mkdir()
        elif mutation == 'claim':
            (path / '.submit-claim').write_bytes(b'Claimed permanently; never resubmit this Attempt.\n')
        elif mutation == 'status':
            status = path / 'status.json'
            status.write_bytes(status.read_bytes() + b'\n')
        else:
            source, = (Path.home() / '.config/ag/manual-writers').rglob('*.claim.json')
            source.write_bytes(source.read_bytes() + b' ')
        return result

    monkeypatch.setattr(records, '_manual_accounting', classify)
    with pytest.raises(ValueError, match='changed'):
        records.read_pbs_reservations(cfg)


def test_legacy_originals_are_not_endorsed_later(cfg, mounts):
    devices, digests = mounts
    root = Path(cfg['local']['studies_root']) / 'original'
    study.init(cfg, root.name)
    digests[root] = None
    records._register_study(root)
    with autonomy.manual_write_guard(cfg, root.name, action='prepare'):
        pass
    before = snapshot(Path.home())
    digests[root] = 'a' * 64
    records._register_study(root)
    records.read_pbs_reservations(cfg)
    assert snapshot(Path.home()) == before
    devices[root] = 1
    with pytest.raises(ValueError, match='binding changed'):
        records.read_pbs_reservations(cfg)


def test_rechecks_directory_used_for_registry_enumeration(cfg, prepared, selector, monkeypatch):
    legacy_prepare(cfg, prepared[0].parent.parent)
    registry = Path.home() / '.config/ag/manual-writers'
    complete = registry.with_name('original-registry')
    registry.rename(complete)
    registry.mkdir()
    read_directory = records._EvidenceReads.directory

    def replace(self, path, *args):
        if path == registry and complete.exists():
            registry.rename(registry.with_name('old-registry'))
            complete.rename(registry)
        return read_directory(self, path, *args)

    monkeypatch.setattr(records._EvidenceReads, 'directory', replace)
    with pytest.raises(ValueError, match='directory changed'):
        records.read_pbs_reservations(cfg)


def test_inventory_and_slurm_ledger_do_not_rebind_closed_pbs_writer(cfg, mounts, tmp_path, monkeypatch):
    from ag import attempt, budget, state, status, submit
    from test_core import Fake, INPUT, allow

    devices, _ = mounts
    study.init(cfg, 'historical')
    root = study.locate(cfg, 'historical')
    devices[root] = 1
    source = tmp_path / 'water.gjf'
    source.write_text(INPUT)
    manifest = attempt.prepare(cfg, method_basis='Synthetic method', study_name='historical',
        template='gaussian', input_path=source, tier='simple', walltime='00:10:00', label='sp')
    allow(monkeypatch)
    fake = Fake(cfg)
    submit.submit(cfg, [manifest['attempt_id']], fake)
    path = attempt.find(cfg, manifest['attempt_id'])
    state.write(path, 'finished', job_id='default:123.fixture')
    devices[root] = 0

    status.check_local_inventory(config.select_cluster(cfg), paths=())
    root_cfg = dict(cfg, clusters={'default': cfg, 'batch': dict(cfg, scheduler='slurm', partition='fixture')})
    batch = config.select_cluster(root_cfg, 'batch')
    ledger = dict(cluster='batch', attempts={})
    budget.write(batch, ledger)
    assert budget.read(batch) == ledger
