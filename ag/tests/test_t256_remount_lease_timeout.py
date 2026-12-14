"""Synthetic remount, lease and status deadline regressions. No cluster transport."""
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from ag import attempt, autonomy, autonomy_submission as records, budget, config, locks, node_targeting, state, status, submit
from ag._pbs_legacy_directories import LegacyDirectories
from ag.transport import Result, SSHTransport, StatusDeadlineExceeded
from test_autonomy import env, ready
from test_core import allow, cfg, Fake, prepared
from test_node_targeting import nodes, targeted
from test_slurm import multi, prepare, SlurmFake, submitted
from test_unknown_start_binding import StartFake
from test_t229_directory_identity import mounts


@pytest.mark.parametrize('failure', [None, 'missing', 'conflicting', 'unfinished', 'bad-completion', 'unbound-pbs'])
def test_remounted_slurm_manual_writer_checks_original_seal(multi, tmp_path, mounts, failure):
    devices, digests = mounts
    root = Path(multi['local']['studies_root']) / 'water'
    devices[root] = 1
    if failure == 'missing':
        digests[root] = None
    path, _ = prepare(multi, tmp_path, 'default' if failure == 'unbound-pbs' else 'batch')
    with autonomy.manual_write_guard(multi, root.name, action='prepare') as registration:
        pass
    writer = registration['writer_id']
    with autonomy.disk.manual_writers(registration['study_key']) as store:
        claim = store.read(writer + '.claim.json')
        old = store.read(writer + '.complete.json')
        if failure in ('unfinished', 'bad-completion'):
            os.unlink(writer + '.complete.json', dir_fd=store.fd)
        if failure == 'bad-completion':
            damaged = json.loads(old)
            damaged['claim_sha256'] = '0' * 64
            store.exclusive(writer + '.complete.json', autonomy.disk.encode(damaged))
    devices[root] = 0
    if failure == 'conflicting':
        digests[root] = 'b' * 64
    elif failure == 'missing':
        digests[root] = 'a' * 64

    def next_writer():
        ids = [] if failure == 'unbound-pbs' else [path.name]
        return autonomy.manual_write_guard(multi, root.name, action='submit', attempt_ids=ids)

    if failure:
        with pytest.raises(ValueError, match='binding changed|directory seal|completion does not match'):
            with next_writer():
                pytest.fail('Drifted original was accepted without the required evidence')
    else:
        with next_writer():
            assert state.read(path)['state'] == 'prepared'
        with autonomy.disk.manual_writers(registration['study_key']) as store:
            assert store.read(writer + '.claim.json') == claim
            assert store.read(writer + '.complete.json') == old



def test_remount_preserves_unknown_balance_and_detects_orphan_claim(multi, tmp_path, mounts, monkeypatch):
    devices, _ = mounts
    root = Path(multi['local']['studies_root']) / 'water'
    devices[root] = 1
    path, manifest = prepare(multi, tmp_path, label='unknown')
    orphan, _ = prepare(multi, tmp_path, label='orphan')
    selected = config.for_manifest(multi, manifest)
    fake = SlurmFake(selected)
    fake.qsub = Result(255)
    allow(monkeypatch)
    with pytest.raises(submit.UnknownSubmission):
        submit.submit(multi, [path.name], fake)
    devices[root] = 0
    assert state.read(path)['state'] == 'unknown'
    with autonomy.manual_write_guard(multi, root.name, action='status', attempt_ids=[path.name]):
        assert budget.unobserved_cores(selected, [], budget.read(selected)) == manifest['cores']
    with autonomy.manual_write_guard(multi, root.name, action='submit', attempt_ids=[orphan.name]):
        locks.claim(orphan / '.submit-claim')
        with pytest.raises(ValueError, match='claimed Attempt missing from budget ledger'):
            budget.read(selected)


def test_unsealed_pbs_directory_moved_after_historical_cutoff_is_rejected(tmp_path, monkeypatch):
    root = tmp_path / 'studies'
    original = tmp_path / 'outside'
    root.mkdir()
    original.mkdir()
    name = 'synthetic'
    outside = original / name
    outside.mkdir()
    leaf = root / name
    inode = outside.stat().st_ino
    cutoff = outside.stat().st_ctime_ns
    reads = SimpleNamespace(directory=lambda *_: None)
    verifier = LegacyDirectories(reads)
    monkeypatch.setattr(verifier, '_same_volume', lambda _fd: None)
    monkeypatch.setattr(records._study_directory, 'apfs_object_digest', lambda *_: 'a' * 64)
    birth = (100, 0)

    def attributes(fd, *_):
        assert os.fstat(fd).st_ino == inode
        if leaf.exists():
            return (*birth, root.stat().st_ino, 200, 0)
        return (*birth, original.stat().st_ino, *birth)

    monkeypatch.setattr(records._study_directory, '_attributes', attributes)
    assert verifier._directory_entry(outside).st_ino == inode
    outside.rename(leaf)
    assert leaf.stat().st_ino == inode and leaf.stat().st_ctime_ns > cutoff
    with pytest.raises(ValueError, match='Original PBS directory evidence'):
        verifier._directory_entry(leaf)


def test_reservation_diagnostic_does_not_expose_underlying_error(cfg, monkeypatch):
    monkeypatch.setattr(node_targeting, 'account_servers', lambda _: {'fixture'})
    monkeypatch.setattr(node_targeting, '_own_cores', lambda *_: ({}, 0, 0, set()))
    monkeypatch.setattr(node_targeting, '_check_own_allocations', lambda *_: None)

    def invalid(*args, **kwargs):
        try:
            raise ValueError('Manual writer mismatch /private/hidden-study hidden.example volume-id')
        except ValueError as error:
            raise node_targeting._ReservationEvidenceError(str(error)) from error

    monkeypatch.setattr(node_targeting, '_unobserved_cores', invalid)
    rows = [{}]
    diagnostic = node_targeting.observe_occupied_account(cfg, rows, [], 'fixture', None, response=Result())
    assert diagnostic == dict(occupied_queue_error='Shared-account local reservations could not be verified',
                              occupied_queue_diagnostic=dict(stage='reservation_registry',
                                                             reason='manual_writer_unverified'))
    assert rows == [diagnostic]
    assert node_targeting.account_refusal(cfg, rows[0], 4) == diagnostic['occupied_queue_error']


def test_early_recovery_checks_owner_clears_only_paused_lease_and_audits_finish(env, monkeypatch):
    cfg, root, clock = env
    plan = ready(env)
    started = '2000-01-01T00:00:00+00:00'
    boot = ['a' * 64]
    monkeypatch.setattr(autonomy, '_holder_host', lambda: boot[0])
    monkeypatch.setattr(autonomy, '_process_start', lambda _: started)
    wake = autonomy.start(cfg, root.name, plan['plan_id'], 'synthetic', holder_pid=8401)
    assert wake['state']['lease']['holder_pid'] == 8401
    with pytest.raises(ValueError, match='paused'):
        autonomy.recover_early(cfg, root.name, 'Stop confirmed')
    autonomy.pause(cfg, root.name, 'Synthetic pause')
    with pytest.raises(ValueError, match='PID 8401 is still running'):
        autonomy.recover_early(cfg, root.name, 'Stop confirmed', confirm_process_stopped=True)
    with pytest.raises(ValueError, match='no recovery needed'):
        autonomy.change(cfg, root.name, 'recover', None, None, reason='Still within 90 minutes')
    monkeypatch.setattr(autonomy, '_process_start', lambda _: None)
    boot[0] = 'b' * 64
    with pytest.raises(ValueError, match='boot session'):
        autonomy.recover_early(cfg, root.name, 'Stop confirmed')
    boot[0] = 'a' * 64
    clock[0] += 2
    result = autonomy.recover_early(cfg, root.name, 'Stop confirmed')
    assert result['state']['lease'] is None and result['state']['phase'] == 'paused'
    assert 'UNKNOWN' in result['in_flight_warning']
    assert result['state']['runs'][wake['run_id']]['outcome'] == 'early-recovered'
    log = root / 'autonomy' / 'journal.jsonl'
    recovery = json.loads(log.read_bytes().splitlines()[-1])
    assert recovery['op'] == 'early-recovered'
    assert recovery['data']['pid_check'] == 'process-exited'
    before = log.read_bytes()
    with pytest.raises(ValueError, match='Stale'):
        autonomy.change(cfg, root.name, 'finish', 'forged', 'forged', reason='Synthetic finish')
    assert log.read_bytes() == before
    for _ in range(2):
        with pytest.raises(ValueError, match='Stale'):
            autonomy.change(cfg, root.name, 'finish', wake['run_id'], wake['token'], reason='Synthetic finish')
    events = [json.loads(line) for line in log.read_bytes().splitlines()]
    assert [event['data'] for event in events if event['op'] == 'finish_rejected'] == [
        dict(run_id=wake['run_id'], reason='no_active_lease')]
    assert autonomy.status(cfg, root.name)['seq'] == len(events)


def test_legacy_lease_early_requires_confirmation(env):
    cfg, root, _ = env
    plan = ready(env)
    wake = autonomy.start(cfg, root.name, plan['plan_id'], 'legacy synthetic')
    assert 'holder_pid' not in wake['state']['lease']
    autonomy.pause(cfg, root.name, 'Synthetic pause')
    with pytest.raises(ValueError, match='confirm-process-stopped'):
        autonomy.recover_early(cfg, root.name, 'Legacy stopped')
    result = autonomy.recover_early(cfg, root.name, 'Legacy stopped', confirm_process_stopped=True)
    assert result['state']['lease'] is None
    assert result['state']['phase'] == 'paused'


@pytest.mark.parametrize('timeout', [False, True])
def test_targeted_pbs_lost_reply_publishes_after_last_remote_observation(targeted, monkeypatch, timeout):
    cfg, args = targeted
    monkeypatch.setattr(config, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    manifest = attempt.prepare(cfg, **args)
    path = attempt.find(cfg, manifest['attempt_id'])
    fake = StartFake(cfg, manifest)
    fake.node_text = nodes()
    fake.qsub = Result(255)
    fake.end = dict(PBS_JOBID='123.fixture', returncode=0, finished_at=manifest['created_at'])
    allow(monkeypatch)
    with pytest.raises(submit.UnknownSubmission):
        submit.submit(cfg, [path.name], fake)
    before = (path / 'status.json').read_bytes()
    original = fake.run

    def last_probe(command):
        if command.operation == 'status_probes':
            assert not (path / 'submission.json').exists()
            assert (path / 'status.json').read_bytes() == before
            if timeout:
                raise StatusDeadlineExceeded('Synthetic status observation deadline')
        return original(command)

    monkeypatch.setattr(fake, 'run', last_probe)
    if timeout:
        with pytest.raises(StatusDeadlineExceeded, match='deadline'):
            status.check(cfg, path, fake)
        assert (path / 'status.json').read_bytes() == before
        assert not (path / 'submission.json').exists()
    else:
        result = status.check(cfg, path, fake)
        assert result['state'] == 'finished'
        assert result['node_placement']['source'] == 'node-guard+ag-start.json'
        assert result['job_id'] == 'default:123.fixture'


def test_unknown_deadline_preserves_status_but_revokes_old_observation(cfg, prepared, monkeypatch):
    path, manifest = prepared
    monkeypatch.setattr(config, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    state.write(path, 'submitting')
    state.write(path, 'unknown')
    (path / 'submission-summary.json').write_text(json.dumps(
        {'authorization': {'method': 'autonomy-policy'}}))
    fake = Fake(cfg)
    negative = status.check(cfg, path, fake)
    assert negative['unknown_reconciliation']['start_absent']
    before = (path / 'status.json').read_bytes()

    def timeout(_command):
        raise StatusDeadlineExceeded('Synthetic status observation deadline')

    monkeypatch.setattr(fake, 'run', timeout)
    with pytest.raises(StatusDeadlineExceeded, match='deadline'):
        status.check(cfg, path, fake)
    assert (path / 'status.json').read_bytes() == before
    record = dict(studies_root=str(path.parent.parent.parent), study_id=manifest['study_id'], attempt_id=path.name)
    with pytest.raises(autonomy.ObjectRefused, match='superseded'):
        records._negative_unknown(cfg, record, manifest, {}, {}, negative)


def test_subprocess_budget_preserves_status_and_limits_retry(multi, tmp_path, monkeypatch):
    path, manifest, _ = submitted(multi, tmp_path, monkeypatch)
    selected = config.for_manifest(multi, manifest)
    selected['ssh']['connect_timeout_seconds'] = 60
    transport = SSHTransport(selected, read_only=True)
    from ag import transport as transport_module
    clock, calls, waits = [0], [], []
    before = (path / 'status.json').read_bytes()

    def elapsed(seconds):
        waits.append(seconds)
        clock[0] += seconds

    def fake_ssh(argv, *, timeout, **kwargs):
        assert argv[0] == 'ssh'
        assert 'ServerAliveInterval=15' in argv and 'ServerAliveCountMax=3' in argv
        calls.append(timeout)
        clock[0] += timeout
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(transport_module.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(transport_module.time, 'sleep', elapsed)
    monkeypatch.setattr(transport_module.subprocess, 'run', fake_ssh)
    with pytest.raises(StatusDeadlineExceeded, match='deadline'):
        status.check(selected, path, transport)
    assert len(calls) == 2 and calls[1] < calls[0]
    assert clock[0] == sum(calls) + sum(waits) == 180
    assert waits == [15]
    assert (path / 'status.json').read_bytes() == before
