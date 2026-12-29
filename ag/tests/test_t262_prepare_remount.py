"""Manual preparation after a synthetic device change. No cluster connections."""
from hashlib import sha256
from pathlib import Path

import pytest

from ag import attempt, autonomy, autonomy_submission as records, state
from test_core import cfg, prepared
from test_formchk import prepare_conversion
from test_parent_chk import parent
from test_slurm import multi, prepare
from test_t216_reservation_audit import snapshot
from test_t229_directory_identity import legacy_prepare, legacy_writer, mounts


def registry(root):
    return Path.home() / '.config/ag/manual-writers' / records.study_identity(root)['study_key']


@pytest.mark.parametrize('cluster', ['default', 'batch'])
def test_prepare_after_remount_keeps_original_evidence(multi, tmp_path, mounts, cluster):
    devices, _ = mounts
    first, _ = prepare(multi, tmp_path, cluster)
    root = first.parent.parent
    legacy_prepare(multi, root)
    # A bound observation on another mount leaves a mix of device numbers.
    devices[root] = 1
    with legacy_writer(multi, root, 'status', first.name):
        pass
    devices[root] = 0
    bucket = registry(root)
    before = snapshot(bucket)
    original = snapshot(first)

    second, manifest = prepare(multi, tmp_path, cluster, label='next')
    assert first != second and state.read(second)['state'] == 'prepared'
    assert manifest['cluster'] == cluster
    attempt.verified_files(multi, second, manifest)
    assert snapshot(first) == original
    assert snapshot(bucket) == before
    claims = list(bucket.glob('*.claim.json'))
    assert sorted(autonomy.disk.decode(p.read_bytes())['action'] for p in claims) == ['prepare', 'status']
    for claim in claims:
        completion = claim.with_name(claim.name.replace('.claim.', '.complete.'))
        assert autonomy.disk.decode(completion.read_bytes())['claim_sha256'] == sha256(claim.read_bytes()).hexdigest()


@pytest.mark.parametrize('damage', [
    'missing-seal', 'different-directory', 'missing-completion', 'bad-completion',
    'replaced-claim', 'altered-claim', 'different-inode',
])
def test_prepare_rejects_one_invalid_record_before_writing(multi, tmp_path, mounts, damage):
    devices, digests = mounts
    root = Path(multi['local']['studies_root']) / 'water'
    devices[root] = 1
    if damage == 'missing-seal':
        digests[root] = None
    prepare(multi, tmp_path)
    legacy_prepare(multi, root)
    bucket = registry(root)
    claim, = bucket.glob('*.claim.json')
    completion, = bucket.glob('*.complete.json')
    digests[root] = 'a' * 64
    # One valid registration cannot vouch for another on the same mount.
    prepare(multi, tmp_path, label='other')
    legacy_prepare(multi, root)
    assert len(list(bucket.glob('*.claim.json'))) == 2
    devices[root] = 0
    if damage == 'different-directory':
        digests[root] = 'b' * 64
    elif damage == 'missing-completion':
        completion.unlink()
    elif damage == 'bad-completion':
        receipt = autonomy.disk.decode(completion.read_bytes())
        completion.write_bytes(autonomy.disk.encode(dict(receipt, claim_sha256='0' * 64)))
    elif damage == 'replaced-claim':
        copy = tmp_path / 'copy'
        copy.write_bytes(claim.read_bytes())
        copy.replace(claim)
    elif damage in ('altered-claim', 'different-inode'):
        # Even a matching completion cannot authenticate edited claim bytes.
        data = autonomy.disk.decode(claim.read_bytes())
        if damage == 'different-inode':
            data['study_inode'] += 1
        else:
            data['started_at'] -= 1
        raw = autonomy.disk.encode(data)
        claim.write_bytes(raw)
        receipt = autonomy.disk.decode(completion.read_bytes())
        completion.write_bytes(autonomy.disk.encode(dict(receipt, claim_sha256=sha256(raw).hexdigest())))

    before = snapshot(bucket), snapshot(root)
    with pytest.raises(ValueError, match='binding changed|directory seal|completion does not match'):
        prepare(multi, tmp_path, label='rejected')
    assert (snapshot(bucket), snapshot(root)) == before


def test_prepare_requires_target_and_rechecks_seal_on_exit(multi, tmp_path, mounts):
    devices, digests = mounts
    first, _ = prepare(multi, tmp_path)
    root = first.parent.parent
    legacy_prepare(multi, root)
    devices[root] = 1
    bucket = registry(root)
    before = snapshot(bucket)
    with pytest.raises(ValueError, match='not configured'):
        prepare(multi, tmp_path, cluster='missing')
    with pytest.raises(ValueError, match='binding changed'):
        with autonomy.manual_write_guard(multi, root.name, action='prepare'):
            pytest.fail('No configured target was supplied')
    assert snapshot(bucket) == before

    with pytest.raises(ValueError, match='directory seal'):
        with autonomy.manual_write_guard(multi, root.name, action='prepare', prepare_cluster='batch'):
            digests[root] = 'b' * 64
    assert snapshot(bucket) == before


@pytest.mark.parametrize('cluster', ['default', 'batch'])
@pytest.mark.parametrize('damage', ['missing-pair', 'current-device', 'changed-receipt'])
def test_prepare_binds_remounted_pairs_until_exit(multi, tmp_path, mounts, monkeypatch, cluster, damage):
    devices, _ = mounts
    first, _ = prepare(multi, tmp_path, cluster)
    root = first.parent.parent
    legacy_prepare(multi, root)
    bucket = registry(root)
    claim, = bucket.glob('*.claim.json')
    receipt, = bucket.glob('*.complete.json')
    devices[root] = 1
    original = attempt._prepare

    def change_history(*args, **kwargs):
        result = original(*args, **kwargs)
        completion = autonomy.disk.decode(receipt.read_bytes())
        if damage == 'missing-pair':
            claim.rename(tmp_path / claim.name)
            receipt.rename(tmp_path / receipt.name)
        else:
            if damage == 'current-device':
                data = autonomy.disk.decode(claim.read_bytes())
                data['study_device'] = records.study_identity(root)['study_device']
                raw = autonomy.disk.encode(data)
                claim.write_bytes(raw)
                completion['claim_sha256'] = sha256(raw).hexdigest()
            else:
                completion['finished_at'] += 1
            receipt.write_bytes(autonomy.disk.encode(completion))
        return result

    monkeypatch.setattr(attempt, '_prepare', change_history)
    with pytest.raises(ValueError, match='Remounted manual writer evidence changed'):
        prepare(multi, tmp_path, cluster, label='next')
    assert set(bucket.iterdir()) == (set() if damage == 'missing-pair' else {claim, receipt})


def test_prepare_allows_other_writers_to_append_after_remount(multi, tmp_path, mounts):
    devices, _ = mounts
    first, _ = prepare(multi, tmp_path)
    root = first.parent.parent
    legacy_prepare(multi, root)
    devices[root] = 1
    bucket = registry(root)
    claim, = bucket.glob('*.claim.json')
    receipt, = bucket.glob('*.complete.json')
    original = claim.read_bytes(), receipt.read_bytes()
    with autonomy.manual_write_guard(multi, root.name, action='prepare', prepare_cluster='batch'):
        with autonomy.manual_write_guard(multi, root.name, action='status', attempt_ids=[first.name]):
            pass
        assert set(bucket.iterdir()) == {claim, receipt}
        with autonomy.manual_write_guard(multi, root.name, action='submit', attempt_ids=[first.name]) as writer:
            pass
    assert (claim.read_bytes(), receipt.read_bytes()) == original
    assert (bucket / (writer['writer_id'] + '.complete.json')).is_file()
    assert len(list(bucket.glob('*.complete.json'))) == 2


def test_prepare_formchk_on_default_entry_after_remount(mounts, cfg, parent):
    devices, _ = mounts
    source, original = parent
    devices[source.parent.parent] = 1
    before = snapshot(source)
    child, manifest = prepare_conversion(cfg, parent)
    assert manifest['parent_chk']['attempt_id'] == original['attempt_id']
    attempt.verified_files(cfg, child, manifest)
    assert snapshot(source) == before


def test_prepare_rejects_replaced_studies_root_with_same_leaf(multi, tmp_path, monkeypatch):
    # Keep the real root + leaf digest construction. Simulate only the device
    # number and the APFS object data so the test also runs on Linux.
    identify = records.study_identity
    monkeypatch.setattr(records._study_directory, 'apfs_object_digest', lambda fd, ino: f'{ino:064x}')
    first, _ = prepare(multi, tmp_path)
    root = first.parent.parent
    legacy_prepare(multi, root)
    old = identify(root)
    moved = root.parent.rename(tmp_path / 'previous')
    root.parent.mkdir()
    (moved / root.name).rename(root)
    assert identify(root)['study_inode'] == old['study_inode']

    def remounted(path, **kwargs):
        return dict(identify(path, **kwargs), study_device=old['study_device'] + 1)

    monkeypatch.setattr(records, 'study_identity', remounted)
    before = snapshot(registry(root)), snapshot(root)
    with pytest.raises(ValueError, match='directory seal'):
        prepare(multi, tmp_path, label='rejected')
    assert (snapshot(registry(root)), snapshot(root)) == before


def test_prepare_with_native_apfs_seal(multi, tmp_path, monkeypatch):
    """Use real temporary APFS objects where available. Only the device number changes."""
    first, _ = prepare(multi, tmp_path, cluster='default')
    root = first.parent.parent
    identify = records.study_identity
    if 'apfs_directory_sha256' not in identify(root, apfs=True):
        pytest.skip('Temporary study does not expose a writable APFS identity')
    legacy_prepare(multi, root)
    bucket = registry(root)
    claim, = bucket.glob('*.claim.json')
    original = claim.read_bytes()

    def remounted(path, **kwargs):
        identity = identify(path, **kwargs)
        identity['study_device'] += 1
        return identity

    monkeypatch.setattr(records, 'study_identity', remounted)
    second, _ = prepare(multi, tmp_path, cluster='default', label='native')
    assert state.read(second)['state'] == 'prepared'
    assert claim.read_bytes() == original
    with autonomy.disk.manual_writers(identify(root)['study_key']) as store:
        assert records.sealed_writer_remount(store, claim.name, original, root, remounted(root))
