"""Exercise the actual POSIX probe scripts with synthetic shell functions only."""
from pathlib import Path
import os
import re
import shlex
import subprocess

import pytest
from ag import cli, config, doctor, monitor, remote, status, transport
from ag.transport import Result, SSHTransport, TransportError
from test_core import Fake, cfg, job_text, prepared
from test_slurm import multi, SlurmFake


@pytest.mark.parametrize('detail,auth', [
    ('Permission denied (publickey)', True),
    ('Host key verification failed', True),
    ('REMOTE HOST IDENTIFICATION HAS CHANGED\nBroken pipe', True),
    ('read /synthetic/file: Permission denied', False),
])
def test_read_retry_uses_original_ssh_diagnostic(cfg, monkeypatch, detail, auth):
    cfg['ssh']['host'] = 'publickey'  # The stored error redacts this method.
    calls, sleeps = [], []
    replies = iter([Result(255, stderr=detail), Result(stdout='recovered')])
    monkeypatch.setattr(subprocess, 'run', lambda argv, **kw: calls.append(argv) or next(replies))
    monkeypatch.setattr(transport.time, 'sleep', sleeps.append)
    result = SSHTransport(cfg, read_only=True).run(remote.jobs())
    assert len(calls) == (1 if auth else 2)
    assert sleeps == ([] if auth else [15])
    assert result.returncode == (255 if auth else 0)
    assert 'publickey' not in result.stderr


@pytest.mark.parametrize('detail', ['Broken pipe', 'Control socket connect: refused',
                                    'mux_client_request_session: read from master failed',
                                    'mux_client_hello_exchange: master refused',
                                    'Connection reset by peer'])
@pytest.mark.parametrize('mode', ['read', 'monitor', 'write'])
def test_mux_cleanup_and_replay_policy(cfg, monkeypatch, detail, mode):
    client = (monitor.MonitorTransport if mode == 'monitor' else SSHTransport)(cfg, read_only=mode != 'write')
    command = remote.cancel('123') if mode == 'write' else remote.jobs()
    calls, sleeps = [], []

    def run(argv, **kw):
        calls.append(argv)
        if '-O' in argv:
            assert argv == ['ssh', '-F', cfg['ssh']['config_file'], '-O', 'exit', cfg['ssh']['host']]
            assert kw == dict(timeout=5, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
            return Result()
        assert argv[-1] == command.text
        return Result(255, stderr=detail) if len(calls) == 1 else Result()

    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(transport.time, 'sleep', sleeps.append)
    result = client.run(command)
    assert len(calls) == (3 if mode == 'read' else 2)
    assert result.returncode == (0 if mode == 'read' else 255)
    assert sleeps == ([15] if mode == 'read' else [])


@pytest.mark.parametrize('error', [OSError('synthetic'), subprocess.TimeoutExpired('ssh', 5)])
def test_cleanup_failure_keeps_original_error_and_bound(cfg, monkeypatch, error):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        if '-O' in argv:
            raise error
        return Result(255, stderr='Broken pipe')
    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(transport.time, 'sleep', lambda _: None)
    result = SSHTransport(cfg, read_only=True).run(remote.jobs())
    assert result.returncode == 255 and 'Broken pipe' in result.stderr
    assert len(calls) == 3 and '-O' in calls[1]


def test_non_ssh_exit_does_not_clean_mux(cfg, monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, 'run', lambda argv, **kw: calls.append(argv) or Result(1, stderr='Broken pipe'))
    result = SSHTransport(cfg, read_only=True).run(remote.jobs())
    assert result.returncode == 1 and len(calls) == 1


def test_auth_255_with_undecodable_stdout_still_returns_without_retry(cfg, monkeypatch):
    original_run = subprocess.run
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        return original_run(['/bin/sh', '-c', r"printf '\377'; printf 'Permission denied (publickey)' >&2; exit 255"],
                            **kwargs)
    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(transport.time, 'sleep', lambda _: pytest.fail('unexpected retry'))
    result = SSHTransport(cfg, read_only=True).run(remote.jobs())
    assert result.returncode == 255 and result.stdout == '\ufffd' and len(calls) == 1


def local_shell(command, functions, **env):
    shell, option, script = shlex.split(command.text)
    assert [shell, option] == ['sh', '-c']
    # PATH is empty of tools. Only POSIX builtins and these fixture functions run.
    return subprocess.run(['/bin/sh', '-c', functions + '\n' + script], capture_output=True,
                          env={'PATH': '/synthetic/no-tools', **env}, encoding='utf-8', check=True)


class InventoryShell:
    def __init__(self, user='fixture', id_rc=0, jobs='', jobs_rc=0):
        self.env = dict(OWNER=user, ID_RC=str(id_rc), JOBS=jobs, JOBS_RC=str(jobs_rc))
        self.calls = []

    def run(self, command):
        self.calls.append(command)
        response = local_shell(command, '''
id() { test "$*" = "-un" || exit 99; printf '%s\\n' "$OWNER"; return "$ID_RC"; }
qstat() { test "$*" = "-f" || exit 99; printf '%s' "$JOBS"; return "$JOBS_RC"; }
''', **self.env)
        return Result(response.returncode, response.stdout, response.stderr)


def test_inventory_foreign_end_marker_is_job_data():
    name = 'AG_0123456789abcdef END'
    shell = InventoryShell(jobs=job_text({'pbs_job_name': name}, cores=8))
    owner, jobs, used = status.inventory(shell)
    assert (owner, jobs[0]['Job_Name'], used) == ('fixture', name, 8)
    command, = shell.calls
    assert re.fullmatch('[0-9a-f]{16}', command.nonce)
    assert remote.pbs_inventory().nonce != command.nonce


@pytest.mark.parametrize('args,error,match', [
    ({'id_rc': 7, 'jobs_rc': 18}, TransportError, r'identity failed \(exit 7\)'),
    ({'jobs_rc': 18}, TransportError, r'qstat failed \(exit 18\)'),
    ({'user': '-option'}, ValueError, 'identify remote user'),
    ({'user': 'bad name'}, ValueError, 'identify remote user'),
])
def test_inventory_failure_attribution(args, error, match):
    with pytest.raises(error, match=match):
        status.inventory(InventoryShell(**args))


@pytest.mark.parametrize('damage', ['head', 'tail', 'wrong_nonce', 'duplicate', 'order', 'rc', 'extra'])
def test_inventory_rejects_incomplete_or_forged_envelope(damage):
    command = remote.pbs_inventory()
    tag = 'AG_' + command.nonce
    output = InventoryShell().run(command).stdout
    mutations = {
        'head': output.split('\n', 1)[1], 'tail': output.removesuffix(tag + ' END\n'),
        'wrong_nonce': output.replace(tag, 'AG_foreign', 1),
        'duplicate': output.replace(tag + ' jobs RC', tag + ' END\n' + tag + ' jobs RC'),
        'order': output.replace('identity OUT', 'jobs OUT'),
        'rc': output.replace('jobs RC 0', 'jobs RC 256'), 'extra': output + 'extra\n',
    }
    with pytest.raises(ValueError):
        command.parse(mutations[damage])


@pytest.mark.parametrize('owner,empty_only', [(False, False), (True, False), (True, True)])
def test_target_probe_runs_only_selected_scheduler_commands(cfg, owner, empty_only):
    command = remote.pbs_target_probes(cfg, own=owner, queue=empty_only)
    result = local_shell(command, '''
id() { test "$*" = "-un" || return 99; printf 'fixture\n'; }
qstat() {
    case "$*" in
      -f) printf 'all jobs\n';;
      -Q) printf 'queues\n';;
      *) return 99;;
    esac
}
pbsnodes() { test "$*" = "-a" || return 99; printf 'nodes\n'; }
qselect() { test "$*" = "-u fixture" || return 99; printf '123.fixture\n'; }
''')
    expected = {'identity': (0, 'fixture\n'), 'jobs': (0, 'all jobs\n'), 'nodes': (0, 'nodes\n')}
    if owner:
        expected['own_jobs'] = (0, 'AG_OWNER fixture\n123.fixture\nAG_END\n')
    if empty_only:
        expected['queues'] = (0, 'queues\n')
    assert command.steps == tuple(expected) and command.parse(result.stdout) == expected


def test_target_probe_keeps_step_failures_and_envelope_separate(cfg):
    command = remote.pbs_target_probes(cfg, own=True, queue=True)
    result = local_shell(command, '''
id() { printf 'fixture\n'; }
qstat() { return 18; }
pbsnodes() { return 19; }
qselect() { return 20; }
''')
    assert command.parse(result.stdout) == {
        'identity': (0, 'fixture\n'), 'jobs': (18, ''), 'nodes': (19, ''),
        'own_jobs': (20, 'AG_OWNER fixture\n'), 'queues': (18, ''),
    }
    with pytest.raises(ValueError, match='envelope'):
        command.parse(result.stdout.split(' own_jobs RC ', 1)[0])


@pytest.mark.parametrize('extra', ['', 'qselect: unexpected diagnostics\n'])
def test_target_probe_preserves_only_original_ssh_notice(cfg, monkeypatch, extra):
    from ag import pbs
    command = remote.pbs_target_probes(cfg, own=True)
    result = local_shell(command, '''
id() { printf 'fixture\n'; }
qstat() { return 0; }
pbsnodes() { printf 'compute-a\n'; }
qselect() { return 0; }
''')
    notice = transport._OPENSSH_KEX_NOTICE + '\n'
    monkeypatch.setattr(subprocess, 'run',
                        lambda argv, **_: subprocess.CompletedProcess(argv, 0, result.stdout, notice + extra))
    sections = transport.run_probes(SSHTransport(cfg), command)
    assert 'openssh.com' not in sections['own_jobs'].stderr
    assert pbs.query_stderr_ok(sections['own_jobs']) is (not extra)


def test_batch_reads_and_transfer_writes_remain_distinct(cfg, prepared, monkeypatch):
    _, manifest = prepared
    files = ('job.pbs', 'water.gjf')
    dry = SSHTransport(cfg, read_only=True)
    monkeypatch.setattr(dry, '_execute', lambda *_: pytest.fail('started a write'))
    for command in (remote.create_attempt(cfg, manifest, uploaded=files),
                    remote.submit(cfg, manifest, uploaded=files)):
        assert command.operation not in transport.READ_OPERATIONS
        with pytest.raises(ValueError, match='refuses remote writes'):
            dry.run(command)
    for command in (remote.upload_metadata(cfg, manifest, files),
                    remote.pbs_target_probes(cfg, manifest, own=True, queue=True, uploaded=files)):
        assert command.operation in transport.READ_OPERATIONS
        assert 'file_0' in command.steps and 'file_1' in command.steps
    with pytest.raises(ValueError, match='refuses uploads'):
        dry.upload(Path('unused'), manifest, files)


@pytest.mark.parametrize('same_metadata', [False, True])
def test_ssh_identity_caches_static_config_until_changed(cfg, monkeypatch, same_metadata):
    config_file = Path(cfg['ssh']['config_file'])
    config_file.write_text('Host fixture\n  User fixture\n')
    calls = []
    original = config_file.stat()
    if same_metadata:
        # Model a same-length rewrite on a filesystem with coarse mtime/ctime.
        stamp = config._ssh_config_stamp(original)
        monkeypatch.setattr(config, '_ssh_config_stamp', lambda _: stamp)

    def run(argv, **_):
        calls.append(argv)
        username = config_file.read_text().split()[-1]
        return Result(stdout=f'hostname SYNTHETIC\nport 22\nuser {username}\n')

    monkeypatch.setattr(subprocess, 'run', run)
    assert config.cached_ssh_identity(cfg) == ('synthetic', 22, 'fixture')
    assert config.cached_ssh_identity(cfg) == ('synthetic', 22, 'fixture') and len(calls) == 1
    config_file.write_text('Host fixture\n  User changed\n')
    mtime = original.st_mtime_ns + (0 if same_metadata else 1_000_000)
    os.utime(config_file, ns=(original.st_atime_ns, mtime))
    assert config_file.stat().st_size == original.st_size
    assert config.cached_ssh_identity(cfg) == ('synthetic', 22, 'changed')
    assert config.cached_ssh_identity(cfg) == ('synthetic', 22, 'changed') and len(calls) == 2


def test_ssh_identity_rejects_config_rewrite_during_expansion(cfg, monkeypatch):
    config_file = Path(cfg['ssh']['config_file'])
    config_file.write_text('Host fixture\n  User fixture\n')
    stamp = config._ssh_config_stamp(config_file.stat())
    monkeypatch.setattr(config, '_ssh_config_stamp', lambda _: stamp)

    def run(argv, **_):
        config_file.write_text('Host fixture\n  User changed\n')
        return Result(stdout='hostname synthetic\nport 22\nuser fixture\n')

    monkeypatch.setattr(subprocess, 'run', run)
    assert config.cached_ssh_identity(cfg) is None


def test_unknown_account_rechecks_expansion_even_with_warm_cache(cfg, prepared, monkeypatch):
    _, manifest = prepared
    replies = iter(['first-fixture', 'first-fixture', 'other-fixture'])

    def run(argv, **_):
        assert argv[:2] == ['ssh', '-G']
        return Result(stdout=f'hostname {next(replies)}\nport 22\nuser fixture\n')

    monkeypatch.setattr(subprocess, 'run', run)
    first = config.cached_ssh_identity(cfg)
    assert first == status._unknown_account(cfg) == ('first-fixture', 22, 'fixture')
    with pytest.raises(ValueError, match='account changed during query'):
        status._unknown_absence(cfg, manifest, [], 'fixture', first, None)


@pytest.mark.parametrize('directive', ['Include=extra', 'Match all', 'CanonicalizeHostname yes'])
def test_ssh_identity_does_not_cache_an_external_dependency(cfg, monkeypatch, directive):
    Path(cfg['ssh']['config_file']).write_text(directive + '\n')
    answers = iter(['fixture', 'changed'])
    monkeypatch.setattr(subprocess, 'run', lambda *_a, **_k:
                        Result(stdout=f'hostname synthetic\nport 22\nuser {next(answers)}\n'))
    assert config.cached_ssh_identity(cfg) == ('synthetic', 22, 'fixture')
    assert config.cached_ssh_identity(cfg) == ('synthetic', 22, 'changed')


@pytest.mark.parametrize('step,label', [('queues', 'scheduler queues'), ('root_check', 'allowed root'),
                                        ('gaussian', 'gaussian executable'), ('xtb', 'xtb executable'),
                                        ('crest', 'crest executable'), ('parent_chk', 'parent chk Python/proc environment')])
def test_doctor_step_errors_keep_cli_attribution(cfg, monkeypatch, capsys, step, label):
    fake = Fake(cfg)
    fake.probes[step] = Result(23)
    monkeypatch.setattr(transport, 'SSHTransport', lambda *args, **kwargs: fake)
    monkeypatch.setattr(cli, 'load_config', lambda: cfg)
    assert cli.main(['doctor', '--json']) == 2
    assert label + ' failed (exit 23)' in capsys.readouterr().out


@pytest.mark.parametrize('step,label', [('root_check', 'allowed root'), ('gaussian', 'gaussian executable'),
                                        ('xtb', 'xtb executable'), ('crest', 'crest executable')])
def test_slurm_doctor_step_errors(multi, step, label):
    selected = config.select_cluster(multi, 'batch')
    fake = SlurmFake(selected)
    fake.probes[step] = Result(23)
    with pytest.raises(TransportError, match=re.escape(label + ' failed (exit 23)')):
        doctor.doctor(selected, fake)
    assert len(fake.calls) == 7


def test_doctor_real_script_finishes_after_early_failure(cfg):
    command = remote.doctor_probes(cfg)
    result = local_shell(command, '''
qstat() { test "$*" = "-Q" || exit 99; return 9; }
python3() { test "$*" = "--version" || exit 99; printf 'Python 3.6.8\\n'; }
''')
    rows = command.parse(result.stdout)
    assert list(rows) == ['queues', 'root_check', 'gaussian', 'xtb', 'crest', 'parent_chk']
    assert [rows[s][0] for s in rows] == [9, 1, 1, 1, 1, 0]
    assert re.fullmatch(r'Python 3\.6\.8\nproc_fd=(yes|no)\n', rows['parent_chk'][1])


@pytest.mark.parametrize('case', ['queues_output', 'required_error', 'parent_output'])
def test_doctor_non_utf8_through_transport(cfg, monkeypatch, case):
    root = Path(cfg['remote']['allowed_root'])
    root.mkdir()
    g16 = Path(cfg['programs']['gaussian']['g16root']) / 'g16'
    g16.parent.mkdir()
    g16.touch(mode=0o700)
    del cfg['programs']['xtb']
    functions = r'''
id() { printf 'fixture\n'; }
qstat() {
    test "$1" = "-Q" || return 0
    printf '\377'
    if test "$MODE" = "required_error"; then printf 'queue:\377' >&2; return 23; fi
    return 0
}
python3() {
    case "$MODE" in
        required_error) printf 'later error' >&2; return 7;;
        parent_output) printf '\377';;
        *) printf 'Python 3.10.1\n';;
    esac
}
'''
    original_run = subprocess.run
    calls = []

    def run(argv, **kwargs):
        assert argv[0] == 'ssh'
        shell, option, script = shlex.split(argv[-1])
        assert [shell, option] == ['sh', '-c']
        calls.append(script)
        return original_run(['/bin/sh', '-c', functions + '\n' + script], **kwargs,
                            env={'PATH': '/synthetic/no-tools', 'MODE': case})

    monkeypatch.setattr(subprocess, 'run', run)
    client = SSHTransport(cfg, read_only=True)
    if case == 'queues_output':
        assert doctor.doctor(cfg, client)['ok']
    elif case == 'required_error':
        with pytest.raises(TransportError, match=r'scheduler queues failed \(exit 23\).*queue:\ufffd') as error:
            doctor.doctor(cfg, client)
        assert 'later error' not in str(error.value)
    else:
        with pytest.raises(ValueError, match='UTF-8'):
            doctor.doctor(cfg, client)
    assert len(calls) == 2


def test_doctor_malformed_parent_is_cli_validation_error(cfg, monkeypatch):
    fake = Fake(cfg)
    fake.probes['parent_chk'] = Result(stdout='not a version')
    monkeypatch.setattr(transport, 'SSHTransport', lambda *args, **kwargs: fake)
    monkeypatch.setattr(cli, 'load_config', lambda: cfg)
    assert cli.main(['doctor', '--json']) == 1
