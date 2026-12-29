"""PBS remount evidence with synthetic volumes, writer records, and account observations."""
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from ag import _study_directory, autonomy, autonomy_submission as records, config, node_targeting, state, submit
from ag import pbs_retirement as retirement
from ag.transport import Result, TransportError
from test_core import Fake, allow, cfg  # noqa: F401
from test_node_targeting import nodes, queue_site, snapshot, targeted  # noqa: F401
from test_pbs_retirement import EMPTY, historical  # noqa: F401
from test_slurm import multi, prepare  # noqa: F401
from test_t229_directory_identity import legacy_prepare, mounts  # noqa: F401
from test_t263_pbs_history_review import separate_synthetic_writes  # noqa: F401


@pytest.fixture
def retired_remount(cfg, historical, monkeypatch):
    root, key, bucket, account, seal = historical
    original_identity = records.study_identity
    original_tree = retirement._tree
    recorded_device = original_identity(root)['study_device']
    mount = SimpleNamespace(device=recorded_device, inode_delta=0, volume=None, foreign_entry=False)

    def identity(path, *, apfs=False):
        identity = original_identity(path, apfs=apfs)
        if Path(path) == root:
            identity.update(study_device=mount.device, study_inode=identity['study_inode'] + mount.inode_delta)
            if apfs and mount.volume is not None:
                identity['apfs_directory_sha256'] = mount.volume
        return identity

    def tree(path, reads, tree_root=None):
        for row in original_tree(path, reads, tree_root):
            if tree_root is None:
                row[1] = mount.device + int(mount.foreign_entry and row[0] == 'handoff.md')
            yield row

    monkeypatch.setattr(records, 'study_identity', identity)
    monkeypatch.setattr(retirement, '_tree', tree)
    proposal = retirement.review(cfg, key, EMPTY)
    retirement.review(cfg, key, EMPTY, seal=proposal['proposal_sha256'], quote='Synthetic approval')
    mount.device += 1
    return root, bucket, account, seal, mount


def test_original_retirement_survives_remount_and_still_requires_census(cfg, retired_remount):
    root, bucket, account, seal, _ = retired_remount
    before = {p: p.read_bytes() for p in [seal, *bucket.iterdir()]}
    with pytest.raises(ValueError, match='fresh complete live census'):
        records.read_pbs_reservations(cfg, retirement=retirement.Verifier(cfg))

    verifier = retirement.live_verifier(cfg)
    assert records.read_pbs_reservations(cfg, retirement=verifier)['placements'] == []
    assert verifier.checked == {root.name}
    assert all(p.read_bytes() == raw for p, raw in before.items())

    account.active[0]['job_id'] = '123.fixture'
    with pytest.raises(ValueError, match='still has a live PBS job'):
        retirement.live_verifier(cfg)


@pytest.mark.parametrize(('damage', 'message'), [
    ('unsealed', 'original file binding'),
    ('conflicting-seal', 'original file binding'),
    ('copied', 'original file binding'),
    ('wrong-volume-or-root', 'directory identity changed'),
    ('wrong-inode', 'directory identity changed'),
    ('new-entry', 'Retired study directory changed'),
    ('edited-entry', 'Retired study directory changed'),
    ('foreign-entry', 'different mounted volume'),
])
def test_retirement_remount_rejects_missing_or_changed_evidence(cfg, retired_remount, monkeypatch, tmp_path,
                                                          damage, message):
    root, _, _, seal, mount = retired_remount
    if damage in {'unsealed', 'conflicting-seal'}:
        matches = _study_directory.matches_binding
        inode = seal.stat().st_ino
        def damaged_match(fd, raw, digest):
            if os.fstat(fd).st_ino == inode:
                return None if damage == 'unsealed' else False
            return matches(fd, raw, digest)
        monkeypatch.setattr(_study_directory, 'matches_binding', damaged_match)
    elif damage == 'copied':
        source = seal.rename(tmp_path / 'original-retirement.json')
        seal.write_bytes(source.read_bytes())
    elif damage == 'wrong-volume-or-root':
        mount.volume = 'b' * 64
    elif damage == 'wrong-inode':
        mount.inode_delta = 1
    elif damage == 'new-entry':
        (root / 'another-file').write_text('Additional synthetic evidence\n')
    elif damage == 'edited-entry':
        (root / 'handoff.md').write_text('Synthetic post-seal modification\n')
    elif damage == 'foreign-entry':
        mount.foreign_entry = True

    with pytest.raises(ValueError, match=message):
        records.read_pbs_reservations(cfg, retirement=retirement.live_verifier(cfg))


@pytest.mark.parametrize('action', ['status', 'fetch', 'submit'])
def test_pbs_guard_reuses_only_original_sealed_claim(multi, tmp_path, mounts, action):
    devices, _ = mounts
    root = Path(multi['local']['studies_root']) / 'water'
    devices[root] = 1
    path, _ = prepare(multi, tmp_path, cluster='default')
    legacy_prepare(multi, root)
    original = Path.home() / '.config/ag/manual-writers' / records.study_identity(root)['study_key']
    before = {member: member.read_bytes() for member in original.iterdir()}
    devices[root] = 0
    with autonomy.manual_write_guard(multi, root.name, action=action, attempt_ids=[path.name]) as registered:
        assert state.read(path)['state'] == 'prepared'
        assert not (original / (registered['writer_id'] + '.complete.json')).exists()
    if action == 'submit':
        assert (original / (registered['writer_id'] + '.complete.json')).is_file()
        assert (original / (registered['writer_id'] + '.claim.json')).is_file()
    else:
        assert set(original.iterdir()) == set(before)
    assert all(member.read_bytes() == raw for member, raw in before.items())


@pytest.mark.parametrize('damage', ['unsealed', 'conflicting', 'unclosed', 'bad-completion', 'wrong-inode'])
def test_pbs_guard_still_rejects_invalid_original_claim(multi, tmp_path, mounts, monkeypatch, damage):
    devices, digests = mounts
    root = Path(multi['local']['studies_root']) / 'water'
    devices[root] = 1
    if damage == 'unsealed':
        digests[root] = None
    path, _ = prepare(multi, tmp_path, cluster='default')
    legacy_prepare(multi, root)
    bucket = Path.home() / '.config/ag/manual-writers' / records.study_identity(root)['study_key']
    completion, = bucket.glob('*.complete.json')
    if damage == 'unclosed':
        completion.unlink()
    elif damage == 'bad-completion':
        bad = autonomy.disk.decode(completion.read_bytes())
        completion.write_bytes(autonomy.disk.encode(dict(bad, claim_sha256='0' * 64)))
    devices[root] = 0
    if damage == 'unsealed':
        digests[root] = 'a' * 64
    elif damage == 'conflicting':
        digests[root] = 'b' * 64
    elif damage == 'wrong-inode':
        identify = records.study_identity
        def wrong_inode(path, **kwargs):
            identity = identify(path, **kwargs)
            return dict(identity, study_inode=identity['study_inode'] + 1)
        monkeypatch.setattr(records, 'study_identity', wrong_inode)
    with pytest.raises(ValueError, match='binding changed|directory seal|completion does not match'):
        with autonomy.manual_write_guard(multi, root.name, action='status', attempt_ids=[path.name]):
            pytest.fail('Invalid remount evidence was accepted')


def test_pbs_remount_retains_unknown_and_current_submit_claim(multi, tmp_path, mounts, monkeypatch):
    devices, _ = mounts
    root = Path(multi['local']['studies_root']) / 'water'
    devices[root] = 1
    unknown, original = prepare(multi, tmp_path, cluster='default', label='unknown')
    current, new = prepare(multi, tmp_path, cluster='default', label='current')
    selected = config.for_manifest(multi, original)
    allow(monkeypatch)
    failed = Fake(selected)
    failed.qsub = Result(255)
    with pytest.raises(submit.UnknownSubmission):
        submit.submit(multi, [unknown.name], failed)

    class InspectDispatch(Fake):
        def run(self, command):
            if command.operation == 'submit':
                assert (current / '.submit-claim').is_file()
                actual = {row['attempt_id']: (row['state'], row['cores'], row['job_id'])
                          for row in records.read_pbs_reservations(multi)['placements']}
                assert actual == {unknown.name: ('unknown', original['cores'], None),
                                  current.name: ('reserved', new['cores'], None)}
            return super().run(command)

    devices[root] = 0
    response, = submit.submit(multi, [current.name], InspectDispatch(selected))
    assert response['state'] == 'submitted'
    assert state.read(unknown)['state'] == 'unknown'


@pytest.mark.parametrize('exception', [ValueError, OSError])
def test_retirement_refusal_reaches_monitor_rows_and_candidates(targeted, monkeypatch, exception):
    cfg, _ = targeted
    queue_site(cfg)
    monkeypatch.setattr(config, 'cached_ssh_identity', lambda cfg: ('fixture', 22, 'fixture'))

    def retire_failure(cfg, **kwargs):
        raise exception('Private retirement evidence is inconsistent at /example/private-identity')

    monkeypatch.setattr(retirement, 'live_verifier', retire_failure)
    rows = node_targeting.strict_nodes(nodes(), [], 'fixture', 'fixture')
    response = Result(stdout='AG_OWNER fixture\nAG_END\n')
    proof = node_targeting.observe_occupied_account(cfg, rows, [], 'fixture', None, response=response)
    diagnostic = dict(stage='reservation_registry', reason='retirement_unverified')
    assert proof == dict(occupied_queue_error='Shared-account local reservations could not be verified',
                         occupied_queue_diagnostic=diagnostic)
    snapshot(cfg, rows)
    candidate = next(row for row in node_targeting.candidates(cfg)['nodes'] if row['name'] == 'compute-a')
    assert candidate['occupied_queue_diagnostic'] == diagnostic
    assert not candidate['selectable']


def test_retirement_transport_failure_propagates(targeted, monkeypatch):
    cfg, _ = targeted
    queue_site(cfg)
    monkeypatch.setattr(config, 'cached_ssh_identity', lambda cfg: ('fixture', 22, 'fixture'))

    def unavailable(cfg, **kwargs):
        raise TransportError('Synthetic read failure')

    monkeypatch.setattr(retirement, 'live_verifier', unavailable)
    rows = node_targeting.strict_nodes(nodes(), [], 'fixture', 'fixture')
    response = Result(stdout='AG_OWNER fixture\nAG_END\n')
    with pytest.raises(TransportError, match='Synthetic read failure'):
        node_targeting.observe_occupied_account(cfg, rows, [], 'fixture', None, response=response)
    assert 'occupied_queue_diagnostic' not in rows[0]
