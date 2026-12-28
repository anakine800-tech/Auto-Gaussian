"""T265 uses real local producers in an isolated HOME, synthetic APFS evidence and fake PBS."""
from pathlib import Path
import os
import socket
import subprocess

import pytest

from ag import _autonomy_store as disk, _pbs_legacy_directories as legacy, _pbs_legacy_events as events
from ag import _study_directory, approval, autonomy, autonomy_submission as records, config
from ag import pbs_final_retirement as final, pbs_history_review as history, pbs_retirement as retire, transport
from test_core import cfg  # noqa: F401
from test_pbs_retirement import EMPTY, historical  # noqa: F401
from test_t263_pbs_history_review import expired, older_sibling, separate_synthetic_writes  # noqa: F401


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail('Unexpected external operation')
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(subprocess, 'Popen', deny)
    monkeypatch.setattr(transport.SSHTransport, 'run', deny)
    monkeypatch.setattr(transport.SSHTransport, 'upload', deny)


def seal(cfg, key):
    preview = final.review(cfg, key)
    assert not preview['sealed'] and not preview['action_permitted']
    result = final.review(cfg, key, seal=preview['proposal_sha256'], quote='Synthetic group review')
    assert result['sealed'] and not result['action_permitted']
    return result['proposal']


def no_events(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail('Final group consulted the old event service')
    monkeypatch.setattr(legacy, '_DarwinEvents', deny)
    monkeypatch.setattr(events, 'event_store_uuid', deny)


def read(cfg):
    return records.read_pbs_reservations(cfg, retirement=retire.live_verifier(cfg))


@pytest.mark.parametrize('expired', ['legacy'], indirect=True)
def test_unbound_index_no_fallback_until_confirmed(cfg, expired, monkeypatch):
    root, key, bucket, anchor, account = expired
    index = history._base() / 'pbs-legacy-event-index.json'
    original = {p: (p.read_bytes(), p.stat().st_ctime_ns) for p in [index, anchor, *bucket.iterdir()]}
    with pytest.raises(legacy._MissingOriginalEvent):
        read(cfg)
    with pytest.raises(legacy._MissingOriginalEvent):
        retire.review(cfg, key, EMPTY)
    with pytest.raises(ValueError, match='Unverified historical index'):
        history.review(cfg, key)
    no_events(monkeypatch)
    proof = seal(cfg, key)
    assert proof['evidence']['historical_dispatch'] == 'unknown'
    assert not os.path.lexists(history._base() / history.REGISTRY)
    for p, before in original.items():
        assert before == (p.read_bytes(), p.stat().st_ctime_ns)
    monkeypatch.setattr(records, '_manual_accounting', lambda *a, **kw: pytest.fail('Retired Attempt classified'))
    records._WRITER_EVIDENCE.clear()
    assert read(cfg)['placements'] == []
    audit = records.audit_reservations(cfg, pbs_cluster='default')
    assert audit['ok'] and not audit['action_permitted'] and audit['pbs']['local_placements'] == []
    assert audit['pbs']['final_retirements'][0]['group'] == key and audit['pbs']['retirement_requires_live_census']
    assert not audit['pbs']['scheduler_queried'] and audit['pbs']['retired_studies'] == [root.name]
    with pytest.raises(FileExistsError):
        seal(cfg, key)
    with pytest.raises(ValueError, match='excludes further study writes'):
        with autonomy.manual_write_guard(cfg, root.name):
            pytest.fail('Writer entered a retired study')
    account.active[0]['job_id'] = '123.fixture'
    with pytest.raises(ValueError, match='live PBS job'):
        read(cfg)


@pytest.mark.parametrize('expired', ['wrong-job', 'wrong-code', 'missing-exit', 'retired-conflict', 'active',
                                     'wrong-start', 'before-claim', 'journal'], indirect=True)
def test_refuse_unproven_local_terminal(cfg, expired):
    with pytest.raises(ValueError):
        final.review(cfg, expired[1])
    assert not (history._base() / final.REGISTRY).exists()


def test_live_publication_checks_and_approval(cfg, expired, monkeypatch):
    from test_t216_reservation_audit import forbid_writes_and_locks, snapshot
    root, key, _, _, account = expired
    before = snapshot(Path.home())
    with monkeypatch.context() as unlocked:
        forbid_writes_and_locks(unlocked)
        proof = final.review(cfg, key)['proposal_sha256']
    assert snapshot(Path.home()) == before
    for supplied, quote in [(proof, ''), ('0' * 64, 'Synthetic'), (proof, None)]:
        with pytest.raises(ValueError):
            final.review(cfg, key, seal=supplied, quote=quote)
    account.exit_missing = True
    with pytest.raises(ValueError, match='terminal receipt'):
        final.review(cfg, key)
    account.exit_missing = False
    original = retire._observe
    calls = []

    def observe(*args):
        rows = original(*args)
        calls.append(1)
        if len(calls) == 1:
            account.active[0]['job_state'] = 'Q'
        return rows

    monkeypatch.setattr(retire, '_observe', observe)
    with pytest.raises(ValueError, match='censuses disagree'):
        final.review(cfg, key, seal=proof, quote='Synthetic')
    assert len(calls) == 2
    assert snapshot(Path.home()) == before


@pytest.mark.parametrize('fault', ['claim', 'proof', 'confirmation', 'pending', 'after-link', 'evidence', 'expired'])
def test_interrupted_publication_never_authorizes(cfg, expired, monkeypatch, fault):
    root, key, _, _, account = expired
    digest = final.review(cfg, key)['proposal_sha256']
    publish = records._publish_study_record
    clock = final.time.monotonic

    def interrupted(*args, **kwargs):
        raise OSError('Interrupted confirmation')

    def write(store, name, *args):
        publish(store, name, *args)
        if name.endswith('.pending'):
            if fault == 'confirmation':
                raise OSError('Interrupted after confirmation write')
            if fault == 'pending':
                during.setattr(os, 'link', interrupted)
            if fault == 'after-link':
                during.setattr(os, 'unlink', interrupted)
            if fault == 'evidence':
                (root / 'new-file').touch()
            if fault == 'expired':
                during.setattr(final.time, 'monotonic', lambda: clock() + final.CENSUS_SECONDS + 1)
        elif (fault == 'claim' and disk.decode(args[0])['schema'] == 'ag-pbs-final-claim/1'
              or fault == 'proof' and disk.decode(args[0])['schema'] == final.SCHEMA):
            raise OSError('Interrupted after original write')

    with monkeypatch.context() as during:
        during.setattr(records, '_publish_study_record', write)
        # Keep interruption injection local, including cleanup of the synthetic HOME.
        with pytest.raises(ValueError, match='publication unverified'):
            final.review(cfg, key, seal=digest, quote='Synthetic')
    assert (history._base() / final.CLAIMS / (key + '.json')).exists()
    assert (history._base() / final.REGISTRY / (key + '.json')).exists() is (fault != 'claim')
    with pytest.raises(ValueError, match='Incomplete final retirement'):
        final.review(cfg, key)
    with pytest.raises(ValueError, match='Incomplete final retirement'):
        read(cfg)


@pytest.mark.parametrize('damage', ['proof-copy', 'copy-pair', 'marker-loss', 'proof-loss', 'hardlink', 'symlink',
                                   'rehashed', 'duplicate-key', 'same-bytes', 'tree', 'unknown', 'new-attempt',
                                   'no-writers', 'extra-writer', 'same-root-copy', 'changed-account'])
def test_every_read_rechecks_originals(cfg, expired, tmp_path, monkeypatch, damage):
    import shutil
    root, key, bucket, anchor, _ = expired
    seal(cfg, key)
    source = history._base() / final.REGISTRY / (key + '.json')
    confirmation = history._base() / final.COMMITS / source.name
    if damage in ('proof-copy', 'copy-pair'):
        shutil.copyfile(source.rename(tmp_path / 'saved'), source)
        if damage == 'copy-pair':
            shutil.copyfile(confirmation.rename(tmp_path / 'confirmed'), confirmation)
    elif damage == 'marker-loss':
        confirmation.unlink()
    elif damage == 'proof-loss':
        source.unlink()
    elif damage == 'hardlink':
        os.link(source, tmp_path / 'extra-link')
    elif damage == 'symlink':
        prior = source.rename(tmp_path / 'saved')
        source.symlink_to(prior)
    elif damage == 'rehashed':
        value = disk.decode(source.read_bytes())
        value['proposal']['evidence']['jobs'] = []
        value['proposal_sha256'] = approval.digest(value['proposal'])
        source.write_bytes(disk.encode(value))
    elif damage == 'duplicate-key':
        source.write_bytes(b'{"quote":"x",' + source.read_bytes()[1:])
    elif damage == 'same-bytes':
        claim = next(bucket.glob('*.claim.json'))
        claim.write_bytes(claim.read_bytes())
    elif damage == 'tree':
        (root / 'study.md').write_text('Edited')
    elif damage == 'unknown':
        next(root.glob('attempts/*/status.json')).write_bytes(disk.encode(dict(state='unknown')))
    elif damage == 'new-attempt':
        (root / 'attempts' / 'unexpected').mkdir()
    elif damage == 'no-writers':
        bucket.rename(tmp_path / 'gone')
    elif damage == 'extra-writer':
        (bucket / ('a' * 32 + '.claim.json')).write_bytes(b'{}')
    elif damage == 'same-root-copy':
        shutil.copytree(root.parent.rename(tmp_path / 'moved'), root.parent)
    elif damage == 'changed-account':
        monkeypatch.setattr(config, 'ssh_identity', lambda _: ('fixture', 22, 'different'))
    with pytest.raises((ValueError, OSError)):
        read(cfg)
    audit = records.audit_reservations(cfg, pbs_cluster='default')
    assert not audit['ok'] and not audit['action_permitted'] and audit['pbs']['local_placements'] is None


def test_verifier_must_be_current_live_and_single_use(cfg, expired):
    key = expired[1]
    seal(cfg, key)
    for invalid in [None, retire.Verifier(cfg), retire.Verifier(cfg, offline=True)]:
        with pytest.raises(ValueError):
            records.read_pbs_reservations(cfg, retirement=invalid)
    stale = retire.live_verifier(cfg)
    stale.census_started -= final.CENSUS_SECONDS + 1
    with pytest.raises(ValueError, match='fresh'):
        records.read_pbs_reservations(cfg, retirement=stale)
    current = retire.live_verifier(cfg)
    assert not records.read_pbs_reservations(cfg, retirement=current)['placements']
    with pytest.raises(ValueError, match='already used'):
        records.read_pbs_reservations(cfg, retirement=current)


def test_original_windows_ignore_closed_no_op_submit(cfg, expired):
    root, key, _, _, _ = expired
    folder = next(root.glob('attempts/*/status.json')).parent
    record = disk.decode((folder / 'submission.json').read_bytes())
    manifest = disk.decode((folder / 'manifest.json').read_bytes())
    windows = [(0, 1), (2, folder.stat().st_ctime_ns + 1)]
    result = final.evidence._approval(root, folder, manifest, record['authorization'], windows)
    assert result == (record['authorization']['approval_id'], {folder.name})
    with pytest.raises(ValueError, match='ambiguous'):
        final.evidence._approval(root, folder, manifest, record['authorization'], windows + windows)


def test_pre_registry_prepared_attempt_and_same_volume_remount(cfg, historical, monkeypatch, tmp_path):
    from contextlib import nullcontext
    from ag import attempt, submit
    from test_core import Fake
    from test_t263_pbs_history_review import _finish

    root, key, bucket, _, _ = historical
    _finish(next(root.glob('attempts/*/status.json')).parent, '123.fixture')
    with monkeypatch.context() as before_registry:
        before_registry.setattr(autonomy, 'manual_write_guard', lambda *args, **kwargs: nullcontext())
        m = attempt.prepare(cfg, study_name=root.name, template='gaussian', input_path=tmp_path / 'water.gjf',
                            tier='simple', walltime='00:30:00', label='later', method_basis='Synthetic')
    # The historical fixture simulates a different study device only. Include
    # that device in the original T245 tree too, then return to the actual one.
    identity = records.study_identity
    tree = retire._tree

    def mounted(path, reads, tree_root=None):
        for row in tree(path, reads, tree_root):
            if tree_root is None:
                row[1] = identity(root)['study_device']
            yield row

    with monkeypatch.context() as initial:
        initial.setattr(retire, '_tree', mounted)
        digest = retire.review(cfg, key, EMPTY)['proposal_sha256']
        retire.review(cfg, key, EMPTY, seal=digest, quote='Original group')

    def remount(path, *, apfs=False):
        return dict(identity(path, apfs=apfs), study_device=Path(path).stat().st_dev)

    monkeypatch.setattr(records, 'study_identity', remount)
    no_events(monkeypatch)
    proposal = seal(cfg, key)
    assert proposal['evidence']['prepared'] == [m['attempt_id']]
    assert read(cfg)['placements'] == []
    claims = set(bucket.iterdir())
    fake = Fake(cfg)
    with pytest.raises(ValueError, match='excludes further study writes'):
        submit.submit(cfg, [m['attempt_id']], fake)
    with pytest.raises(ValueError, match='excludes further study writes'):
        autonomy.initialize(cfg, root.name)
    assert set(bucket.iterdir()) == claims and not fake.operations()
    assert not (root / 'attempts' / m['attempt_id'] / '.submit-claim').exists()

    def replaced(path, *, apfs=False):
        answer = remount(path, apfs=apfs)
        if Path(path) == root.parent and apfs:
            answer['apfs_directory_sha256'] = 'a' * 64
        return answer

    monkeypatch.setattr(records, 'study_identity', replaced)
    with pytest.raises(ValueError, match='evidence changed'):
        read(cfg)
    monkeypatch.setattr(records, 'study_identity', remount)
    for registry in (final.REGISTRY, final.COMMITS):
        (history._base() / registry / (key + '.json')).rename(tmp_path / registry)
    with pytest.raises(ValueError, match='Incomplete final retirement'):
        read(cfg)
    with pytest.raises(ValueError, match='excludes further study writes'):
        submit.submit(cfg, [m['attempt_id']], fake)
    assert set(bucket.iterdir()) == claims and not fake.operations()


def test_cli_and_lock_scope(cfg, expired, monkeypatch, capsys):
    from contextlib import contextmanager
    import sys
    _, key, _, _, account = expired
    original = records.machine_lock
    phases = []
    run = account.run

    @contextmanager
    def mutex(**kwargs):
        with original(**kwargs):
            phases.append('lock')
            yield
            phases.append('unlock')

    def observe(command):
        assert not phases
        return run(command)

    monkeypatch.setattr(account, 'run', observe)
    monkeypatch.setattr(records, 'machine_lock', mutex)
    monkeypatch.setattr(config, 'load_config', lambda: cfg)
    args = ['ag.pbs_final_retirement', '--group', key]
    monkeypatch.setattr(sys, 'argv', args)
    final.main()
    preview = disk.decode(capsys.readouterr().out)
    assert not preview['sealed'] and not phases
    monkeypatch.setattr(sys, 'argv', [*args, '--seal-sha256', preview['proposal_sha256'], '--quote', 'Synthetic'])
    final.main()
    result = disk.decode(capsys.readouterr().out)
    assert result['sealed'] and not result['action_permitted'] and phases == ['lock', 'unlock']


def test_activation_refuses_changed_scope_before_unlink(cfg, expired, monkeypatch):
    root, key, _, _, _ = expired
    digest = final.review(cfg, key)['proposal_sha256']
    link = os.link

    def raced(*args, **kwargs):
        link(*args, **kwargs)
        next(root.glob('attempts/*/status.json')).write_bytes(b'{}')

    monkeypatch.setattr(os, 'link', raced)
    with pytest.raises(ValueError, match='publication unverified'):
        final.review(cfg, key, seal=digest, quote='Synthetic')
    assert (history._base() / final.COMMITS / (key + '.json.pending')).is_file()
    with pytest.raises(ValueError, match='Incomplete final retirement'):
        read(cfg)
