"""T254 regression checks with synthetic shell commands and inert transfers."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import shlex
import subprocess
import threading

import pytest

from ag import attempt, backlog, cli, config, fetch, monitor, remote, review, state, status, submission
from ag.transport import Result, TransportError, _OPENSSH_KEX_NOTICE, run_probes
from test_core import Fake, cfg, job_text, prepared
from test_incomplete_fetch import IncompleteFake, interrupted
from test_monitor import Fake as PBSMonitor
from test_monitor_resilience import Clock, validate_monitor
from test_review import complete, facts, prepare_card, repository
from test_slurm import multi, submitted as slurm_submitted


def _shell(command, setup):
    shell, flag, program = shlex.split(command.text)
    assert (shell, flag) == ('sh', '-c')
    assert command.operation in ('monitor_probes', 'status_probes', 'fetch_probes')
    assert subprocess.run(['/bin/sh', '-n'], input=program, text=True, check=True).returncode == 0
    child = subprocess.run(['/bin/sh', '-c', setup + '\n' + program], capture_output=True,
                           encoding='utf-8', errors='surrogateescape', check=True, timeout=10)
    return Result(child.returncode, child.stdout, child.stderr)


def test_posix_frames_preserve_receipt_bytes_and_section_errors(cfg, prepared):
    _, manifest = prepared
    command = remote.status_probes(cfg, [(manifest, '123.fixture')])
    setup = r'''
python3() {
    for arg; do
        case "$arg" in
           ag-start.json) printf '{"PBS_JOBID":"123.fixture","started_at":"2026-01-01T00:00:00Z"}\000\n'; return;;
           ag-exit.json) printf 'absent\n'; return;;
        esac
    done
    printf 'water.log absent\njob.pbs.out absent\n'
}
qstat() { printf 'qstat: Unknown Job Id Error\n' >&2; return 153; }
'''
    response = _shell(command, setup)
    sections = command.parse_sections(response.stdout)
    assert sections['start_0'][1].endswith('\x00\n')
    assert sections['exit_0'] == (0, 'absent\n', '')
    assert sections['queue'] == (153, '', 'qstat: Unknown Job Id Error\n')

    class Local:
        def run(self, unused):
            return Result(stdout=response.stdout, stderr=_OPENSSH_KEX_NOTICE + '\n')
    probes = run_probes(Local(), command)
    assert probes['exit_0'].openssh_kex_notice
    assert status.scheduler_absent(probes['queue'])
    with pytest.raises(TransportError, match='Invalid byte'):
        status._receipt(manifest, 'ag-start.json', '123.fixture', probes['start_0'])
    forged = response.stdout.replace('absent\n', 'absent\nAG_' + command.nonce + ' END\n', 1)
    with pytest.raises(ValueError, match='envelope'):
        command.parse_sections(forged)


def test_probe_refuses_success_shape_after_outer_255(cfg):
    command = remote.monitor_probes(cfg, 'fixture', own=True)
    fresh = _shell(command, "timeout() { shift 3; \"$@\"; }; qstat() { printf '\\n'; }; pbsnodes() { return 8; }; id() { printf 'fixture\\n'; }; qselect() { :; };")

    assert command.parse_sections(fresh.stdout)['own_jobs'] == (0, 'AG_OWNER fixture\nAG_END\n', '')
    failed = _shell(command, "timeout() { return 124; }; qstat() { :; }; id() { return 2; };")
    sections = command.parse_sections(failed.stdout)
    assert sections['jobs'][0] == 0 and sections['nodes'][0] == 124 and sections['own_jobs'][0] != 0

    no_timeout = _shell(command, "command() { return 1; }; qstat() { :; }; "
                        "pbsnodes() { printf 'fixture rows\n'; }; id() { printf 'fixture\n'; }; qselect() { :; };")
    assert command.parse_sections(no_timeout.stdout)['nodes'] == (0, 'fixture rows\n', '')

    class Local:
        def run(self, unused):
            return Result(255, fresh.stdout, 'synthetic SSH loss')
    with pytest.raises(TransportError, match='exit 255'):
        run_probes(Local(), command)


def test_posix_slurm_active_preserves_exact_stdout_and_skips_sacct(multi, tmp_path, monkeypatch):
    _, manifest, _ = slurm_submitted(multi, tmp_path, monkeypatch)
    cfg = config.for_manifest(multi, manifest)
    command = remote.status_probes(cfg, [(manifest, '123')])
    setup = r'''
id() { printf 'fixture\n'; }
python3() { printf 'absent\n'; }
squeue() { printf '123|synthetic-water|fixture|RUNNING|8|00:00:04|fixture\n'; }
sacct() { printf 'unexpected sacct' >&2; return 7; }
'''
    result = command.parse_sections(_shell(command, setup).stdout)
    assert result['queue'] == (0, '123|synthetic-water|fixture|RUNNING|8|00:00:04|fixture\n', '')
    assert result['accounting_0'] == (0, '', '')
    setup += "\nsqueue() { printf 'Invalid job id specified\\n' >&2; return 1; }\n"
    result = command.parse_sections(_shell(command, setup).stdout)
    assert result['queue'] == (1, '', 'Invalid job id specified\n')
    assert result['accounting_0'] == (7, '', 'unexpected sacct')
    response = _shell(command, setup + '\nsqueue() { :; }\n')
    result = command.parse_sections(response.stdout)
    assert result['queue'] == (0, '', '') and result['accounting_0'][0] == 7
    shared = remote.status_probes(cfg, [(manifest, '123'), (manifest, '124')])
    result = shared.parse_sections(_shell(shared, setup).stdout)
    assert result['queue'] == (1, '', 'Invalid job id specified\n')
    assert result['accounting_0'] == result['accounting_1'] == (0, '', '')
    for script in (
        "printf 'squeue unavailable' >&2; return 1;",
        "printf 'Invalid job id specified'; return 1;",
        "printf 'Invalid job id specified' >&2; return 255;",
        "printf 'malformed queue row\\n';",
    ):
        response = _shell(command, setup + '\nsqueue() { ' + script + ' }\n')
        assert command.parse_sections(response.stdout)['accounting_0'] == (0, '', '')



def test_posix_slurm_monitor_limits_optional_storage(multi):
    cfg = config.select_cluster(multi, 'batch')
    Path(cfg['remote']['ag_root']).mkdir(parents=True)
    command = remote.monitor_probes(cfg, 'fixture', storage_timeout=30)
    setup = r"""
squeue() { printf 'fixture jobs\n'; }
sinfo() { printf 'fixture nodes\n'; }
du() { printf '8\t%s\n' "$4"; }
timeout() {
    test "$1 $2" = "-k 5" || return 8
    case "$3" in
        30) shift 3; "$@";;
        60) return 124;;
        *) return 9;;
    esac
}
"""
    sections = command.parse_sections(_shell(command, setup).stdout)
    assert sections['jobs'] == (0, 'fixture jobs\n', '')
    assert sections['nodes'] == (124, '', '')
    assert sections['storage'] == (0, '8\t' + cfg['remote']['ag_root'] + '\n', '')
    assert command.timeout > 30 + 4 * 60


def test_posix_fetch_probe_detects_missing_and_link_without_other_file_loss(cfg, prepared):
    _, manifest = prepared
    directory = Path(remote.attempt_dir(cfg, manifest))
    directory.mkdir(parents=True)
    (directory / 'water.log').write_bytes(b'water\n')
    names = remote.output_names(manifest)
    setup = r'''
stat() { printf '6 2026-01-01 00:00:00 +0000\n'; }
sha256sum() { printf '%064d  %s\n' 0 "$2"; }
'''
    command = remote.fetch_probes(cfg, manifest, names, incomplete=True)
    sections = command.parse_sections(_shell(command, setup).stdout)
    assert sections['file_0'][0] == 0 and sections['file_0'][1].endswith('  ' + str(directory / 'water.log') + '\n')
    assert sections['file_1'] == (0, 'absent\n', '')
    (directory / 'job.pbs.out').symlink_to(directory / 'water.log')
    sections = command.parse_sections(_shell(command, setup).stdout)
    assert sections['file_0'][0] == 0 and sections['file_1'][0] != 0


def _bind(path, manifest, job, lifecycle=None):
    state.write(path, 'submitting')
    submission.record(path, manifest, job)
    state.write(path, 'submitted', job_id=submission.qualified(manifest, job))
    if lifecycle:
        state.write(path, lifecycle)


def _second(cfg, tmp_path, label='next'):
    manifest = attempt.prepare(cfg, study_name='smoke', template='gaussian', input_path=tmp_path / 'water.gjf',
                               tier='simple', walltime='00:30:00', label=label, method_basis='兜底方法：合成测试')
    return attempt.find(cfg, manifest['attempt_id']), manifest


def _cli_fixture(cfg, fake, monkeypatch):
    monkeypatch.setattr(cli, 'load_config', lambda **kw: cfg)
    monkeypatch.setattr('ag.transport.SSHTransport', lambda *a, **kw: fake)


def test_status_shared_queue_isolates_invalid_job_row(cfg, prepared, tmp_path, monkeypatch, capsys):
    first, fm = prepared
    second, sm = _second(cfg, tmp_path)
    _bind(first, fm, '123.fixture')
    _bind(second, sm, '124.fixture')
    fake = Fake(cfg)
    fake.job = Result(stdout='Job Id: 123.fixture\nnot-an-attribute\n' +
                      job_text(sm).replace('123.fixture', '124.fixture'))
    _cli_fixture(cfg, fake, monkeypatch)
    assert cli.main(['status', first.name, second.name, '--json']) == 1
    results = json.loads(capsys.readouterr().out)
    assert 'error' in results[0] and results[1]['state'] == 'running'
    assert fake.operations() == ['status_probes']
    assert 'qstat -f 123.fixture 124.fixture' in fake.calls[0].text
    assert state.read(first)['state'] == 'submitted'


def test_delayed_status_consumer_cannot_extend_pbs_window(cfg, prepared, tmp_path, monkeypatch, capsys):
    first, fm = prepared
    second, sm = _second(cfg, tmp_path)
    _bind(first, fm, '123.fixture')
    _bind(second, sm, '124.fixture')
    fake = Fake(cfg)
    now = [1000]
    monkeypatch.setattr(status.time, 'time', lambda: now[0])
    status.check(cfg, first, fake)
    status.check(cfg, second, fake)
    now[0] = 1009
    fake.job = Result(stdout=job_text(fm, state_='C') + job_text(sm, state_='C').replace('123.fixture', '124.fixture'))
    # Keep the same inactive scheduler state as the first observation.
    for path, job in ((first, '123.fixture'), (second, '124.fixture')):
        current = state.read(path)
        prior = dict(current['incomplete_observations'][0], scheduler_state='C', job_id=job)
        state.write(path, current['state'], incomplete_observations=[prior])
    original = status._known_probe
    def delayed(*args):
        probe = original(*args)
        now[0] = 1065
        return probe
    monkeypatch.setattr(status, '_known_probe', delayed)
    _cli_fixture(cfg, fake, monkeypatch)
    assert cli.main(['status', first.name, second.name, '--json']) == 0
    rows = json.loads(capsys.readouterr().out)
    assert all(row['state'] == 'awaiting_second_observation' and row['scheduler_observed_at'] == 1009 for row in rows)


@pytest.mark.parametrize('reserve_descriptors', [False, True])
def test_two_hash_batches_and_failed_attempt_keeps_its_partial(
        cfg, prepared, tmp_path, monkeypatch, capsys, reserve_descriptors):
    if not reserve_descriptors:
        monkeypatch.setattr(fetch, 'MAX_STAGED_DESCRIPTORS', 1)
    first, fm = prepared
    second, sm = _second(cfg, tmp_path)
    _bind(first, fm, '123.fixture', 'finished')
    _bind(second, sm, '124.fixture', 'finished')
    fake = Fake(cfg)
    fake.files = {'water.log': b'fixture', 'job.pbs.out': b'scheduler'}
    original = fake.download
    stages = []

    def download(manifest, name, destination):
        original(manifest, name, destination)
        if name == 'water.log':
            stages.append(destination)
        elif manifest['attempt_id'] == first.name:
            stages[0].write_bytes(b'changed')
    fake.download = download
    _cli_fixture(cfg, fake, monkeypatch)
    assert cli.main(['fetch', first.name, second.name, '--json', '--no-facts']) == 1
    rows = json.loads(capsys.readouterr().out)
    assert 'Local output changed' in rows[0]['error'] and rows[1]['state'] == 'fetched'
    assert fake.operations().count('fetch_probes') == (4 if reserve_descriptors else 3)
    assert stages[0].read_bytes() == b'changed'
    assert sorted(p.name for p in (first / 'outputs').iterdir()) == ['.partial']
    assert (second / 'outputs/water.log').read_bytes() == b'fixture'


@pytest.mark.parametrize('reserve_descriptors', [False, True])
def test_incomplete_two_hash_batches_and_staged_replacement(cfg, interrupted, monkeypatch, reserve_descriptors):
    if not reserve_descriptors:
        monkeypatch.setattr(fetch, 'MAX_STAGED_DESCRIPTORS', 1)
    path, manifest, original = interrupted
    fake = IncompleteFake(manifest, files=original.files | {'job.pbs.out': b'scheduler'})
    # The persisted observations must have covered both remotely present files.
    current = state.read(path)
    presence = fetch._presence(fetch._remote_outputs(cfg, manifest, fake, incomplete=True))
    state.write(path, 'interrupted', incomplete_observations=[
        dict(item, outputs=presence) for item in current['incomplete_observations']])
    fake.calls.clear()
    transfer = fake.download
    stages = []
    def download(m, name, target):
        transfer(m, name, target)
        if name == 'water.log':
            stages.append(target)
        else:
            stages[0].rename(stages[0].with_suffix('.retained'))
            stages[0].write_bytes(fake.files['water.log'])
    fake.download = download
    with pytest.raises(ValueError, match='Local output changed'):
        fetch.fetch(cfg, path, fake, incomplete=True)
    assert [c.operation for c in fake.calls].count('fetch_probes') == (2 if reserve_descriptors else 1)
    assert stages[0].with_suffix('.retained').is_file()
    assert not list(path.glob('fetch-incomplete-*.json')) and not (path / 'outputs/water.log').exists()


def test_successful_incomplete_keeps_two_metadata_checks(cfg, interrupted):
    path, manifest, fake = interrupted
    fake.calls.clear()
    assert fetch.fetch(cfg, path, fake, incomplete=True)['files'] == ['water.log']
    assert [command.operation for command in fake.calls] == ['fetch_probes', 'jobs', 'receipt'] * 2
    record = fetch.incomplete_record(path)[1]
    assert record['missing'] == ['job.pbs.out']
    assert record['outputs']['water.log']['size'] == len(fake.files['water.log'])


def test_program_exit_code_not_reused_as_status_or_fetch_cli_code(multi, tmp_path, monkeypatch, capsys):
    path, manifest, fake = slurm_submitted(multi, tmp_path, monkeypatch)
    fake.accounting = Result(stdout=f'123|{path.name}|fixture|FAILED|1:0|00:01:00|8\n')
    _cli_fixture(multi, fake, monkeypatch)
    assert cli.main(['status', path.name, '--json']) == 0
    row, = json.loads(capsys.readouterr().out)
    assert row['exit_code'] == 1 and fake.operations() == ['status_probes']
    fake.files = {name: b'synthetic' for name in remote.output_names(manifest)}
    assert cli.main(['fetch', path.name, '--json', '--no-facts']) == 0
    row = json.loads(capsys.readouterr().out)
    assert row['state'] == 'fetched' and row['exit_code'] == 1


def test_watch_repeats_fast_entry_while_slow_ssh_stays_in_flight(multi, monkeypatch):
    clock = Clock(monkeypatch)
    multi['clusters']['batch'] = deepcopy(multi['clusters']['default'])
    slow_started, release_slow = threading.Event(), threading.Event()
    root = Path(multi['local']['studies_root']) / '.ag-monitor'
    counts = {'batch': 0, 'default': 0}
    original_publish = monitor.publish
    original_snapshot = monitor.empty_snapshot
    monkeypatch.setattr(monitor, 'empty_snapshot',
                        lambda *args: dict(original_snapshot(*args), sampled_at=monitor.iso_at(clock.now)))

    def publish(folder, snapshot, **kwargs):
        original_publish(folder, snapshot, **kwargs)
        if folder.name == 'batch':
            validate_monitor(snapshot)
            assert not (root / 'default/latest.json').exists()
            if counts['batch'] == 1:
                clock.advance(31)
            else:
                release_slow.set()

    def make(entry, **kwargs):
        fake = PBSMonitor()
        original = fake.run
        name = entry['_cluster']
        def run(command):
            if command.operation != 'monitor_probes':
                return original(command)
            counts[name] += 1
            if name == 'default':
                slow_started.set()
                assert release_slow.wait(8)
                return Result(255, stderr='synthetic outage')
            assert slow_started.wait(4)
            return original(command)
        fake.run = run
        return fake
    monkeypatch.setattr(monitor, 'MonitorTransport', make)
    monkeypatch.setattr(monitor, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    monkeypatch.setattr(monitor, 'publish', publish)
    monkeypatch.setattr(monitor.time, 'sleep', lambda _: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert monitor.run_clusters(multi, 30) == 0
    assert counts == {'batch': 2, 'default': 1}
    cache = monitor.cache_dir(config.select_cluster(multi, 'batch'))
    assert len((cache / 'history.jsonl').read_text().splitlines()) == 2
    assert not json.loads((root / 'default/latest.json').read_text())['ok']


def test_watch_default_parallel_slots_preserve_queued_and_inflight_retry(multi, monkeypatch, capsys):
    for name in ('batch', 'third-a', 'third-b', 'zz-next', 'zz-retry'):
        multi['clusters'][name] = deepcopy(multi['clusters']['default'])
    stalled = {name: threading.Event() for name in ('default', 'third-a', 'third-b')}
    release, retry_started = threading.Event(), threading.Event()
    samples = {name: 0 for name in multi['clusters']}

    def make(entry, **kwargs):
        fake = PBSMonitor()
        run = fake.run
        name = entry['_cluster']

        def observe(command):
            assert command.operation == 'monitor_probes' or command.operation in ('jobs', 'queues', 'nodes')
            if command.operation != 'monitor_probes':
                return run(command)
            samples[name] += 1
            if name in stalled:
                stalled[name].set()
                assert release.wait(10)
            elif name == 'batch':
                assert all(event.wait(4) for event in stalled.values())
                assert monitor.retry(multi, 'zz-retry', json_output=True, track=True) == 0
                assert monitor.retry(multi, 'default', json_output=True, track=True) == 0
            elif name == 'zz-retry':
                retry_started.set()
                release.set()
            elif name == 'zz-next':
                assert retry_started.is_set()
            return run(command)

        fake.run = observe
        return fake

    monkeypatch.setattr(monitor, 'MonitorTransport', make)
    monkeypatch.setattr(monitor, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    monkeypatch.setattr(monitor.time, 'sleep', lambda _: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert monitor.run_clusters(multi, 30) == 0
    assert all(count == 1 for count in samples.values())
    queued, inflight, _ = map(json.loads, capsys.readouterr().out.splitlines())
    assert (queued['result'], inflight['result']) == ('queued', 'in_progress')
    for name, request, trigger in (('zz-retry', queued, 'manual'), ('default', inflight, 'scheduled')):
        cache = monitor.cache_dir(config.select_cluster(multi, name))
        value = monitor.retry_status(cache, name)
        assert value['request_id'] == request['request_id'] and value['state'] == 'finished'
        snapshot = json.loads((cache / 'latest.json').read_text())
        validate_monitor(snapshot)
        assert snapshot['sampling']['trigger'] == trigger
    control = monitor.read_control(monitor.control_root(multi) / monitor.WATCH_FILE)
    assert control['retry_tracking_version'] == 1



def test_local_backlog_and_measured_timings(cfg, tmp_path, repository, monkeypatch, capsys):
    reviewed, manifest = prepare_card(cfg, tmp_path)
    archived, am = _second(cfg, tmp_path, 'historical')
    pending, pm = _second(cfg, tmp_path, 'pending')
    skeleton, km = _second(cfg, tmp_path, 'skeleton')
    for path, item, job in ((reviewed, manifest, '121.fixture'), (archived, am, '122.fixture'),
                            (pending, pm, '123.fixture'), (skeleton, km, '124.fixture')):
        _bind(path, item, job, 'finished')
    state.write(reviewed, 'fetched', receipts={'start': dict(PBS_JOBID='121.fixture', started_at='2026-01-01T00:00:00Z'),
                                            'exit': dict(PBS_JOBID='121.fixture', finished_at='2026-01-01T02:00:00Z')})
    state.write(skeleton, 'fetched')
    facts(reviewed, manifest, schema='ag-facts/1', program='gaussian', basis_functions=25)
    review.init(reviewed)
    complete(reviewed)
    (skeleton / 'review.md').write_text('| criterion | evidence | conclusion |\n')
    before = {p: p.read_bytes() for p in Path(cfg['local']['studies_root']).rglob('*') if p.is_file()}
    monkeypatch.setattr(cli, 'load_config', lambda *, local_only: cfg if local_only else pytest.fail('full config'))
    monkeypatch.setattr('ag.transport.SSHTransport', lambda *a, **k: pytest.fail('local report constructed SSH'))
    assert cli.main(['backlog', '--study', 'smoke', '--archived', archived.name,
                     '--needs-successor', reviewed.name, '--json']) == 0
    row, = json.loads(capsys.readouterr().out)['studies']
    assert row['finished_unfetched'][0]['attempt_id'] == pending.name
    assert row['fetched_unreviewed'][0]['attempt_id'] == skeleton.name
    assert row['reviewed_waiting_for_successor'][0]['attempt_id'] == reviewed.name
    assert row['archived'][0]['attempt_id'] == archived.name
    assert cli.main(['timings', '--study', 'smoke', '--json']) == 0
    report = json.loads(capsys.readouterr().out)
    group, = report['groups']
    assert group['basis_scale'] == '25 functions'
    assert group['task_type'] == 'gaussian:opt+freq'
    assert group['sample_count'] == 1 and group['median_hours'] == group['min_hours'] == group['max_hours'] == 2
    assert {sample['attempt_id'] for sample in report['unknown']} == {archived.name, pending.name, skeleton.name}
    assert before == {p: p.read_bytes() for p in before}
