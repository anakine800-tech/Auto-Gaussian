"""Probe counts include the SCP process and any SSH prechecks it starts."""
from pathlib import Path
import os
import shlex
import subprocess
import sys

import pytest
from ag import approval, attempt, autonomy_submission, config, confirm, monitor, remote, state, submit
from ag.transport import Result, SSHTransport
from test_approval import policy as submit_policy
from test_core import cfg
from test_node_targeting import OwnListFake, nodes, queue_site, snapshot, targeted


@pytest.fixture
def named_submission(targeted, monkeypatch):
    cfg, args = targeted
    monkeypatch.setattr(config, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    with autonomy_submission.machine_lock():
        pass

    def setup(site, mode):
        fake = OwnListFake(cfg)
        fake.node_text = nodes() + nodes().replace('compute-a', 'compute-b')
        fake.qstat = Result()
        fake.account = Result(stdout='AG_OWNER fixture\nAG_END\n')
        fake.queue_text = 'Queue Tot Que Run\nbatch 0 0 0\n'
        if site != 'basic':
            queue_site(cfg)
        if site == 'empty-only':
            args['target_node'] = 'compute-b'
        snapshot(cfg, monitor.observation(cfg, fake, 'fixture')['cluster']['nodes'])
        manifest = attempt.prepare(cfg, **args)
        path = attempt.find(cfg, manifest['attempt_id'])
        if mode == 'approval':
            record = approval.create(cfg, args['study_name'], [path.name], 'Synthetic test authorization')
            authorization = {'approval_id': record['id']}
        else:
            submit_policy(cfg, studies=[args['study_name']], max_cores_per_job=24, max_walltime=args['walltime'],
                          allowed_nodes={'default': [args['target_node']]})
            authorization = {'policy_name': 'validation'}
        fake.job = Result(stdout=f"Job Id: 123.fixture\n    Job_Name = {manifest['pbs_job_name']}\n    job_state = Q\n")
        fake.calls.clear()
        return cfg, path, manifest, fake, authorization

    return setup


@pytest.mark.parametrize('mode', ['approval', 'policy'])
@pytest.mark.parametrize('site', ['basic', 'occupied', 'empty-only'])
def test_named_pbs_submit_uses_six_ssh_or_scp_calls(named_submission, monkeypatch, site, mode):
    cfg, path, manifest, fake, authorization = named_submission(site, mode)
    monkeypatch.setattr(confirm, 'confirm', lambda _: pytest.fail('unexpected dialog'))
    original_verified = attempt.verified_files
    verified = []

    def verify(cfg, path, manifest):
        verified.append(path)
        return original_verified(cfg, path, manifest)

    monkeypatch.setattr(attempt, 'verified_files', verify)
    monkeypatch.setattr(attempt, 'resource_references', lambda *_: pytest.fail('unexpected resource history scan'))
    real_upload = SSHTransport(cfg)
    uploads = []

    def scp(argv, timeout, operation, number):
        assert argv[0] == 'scp' and number == 1
        uploads.append(argv)
        return Result()

    monkeypatch.setattr(real_upload, 'run', fake.run)
    monkeypatch.setattr(real_upload, '_logged_execute', scp)
    fake_upload = fake.upload

    def transfer(local, manifest, name):
        real_upload.upload(local, manifest, name)
        fake_upload(local, manifest, name)

    monkeypatch.setattr(fake, 'upload', transfer)
    result = submit.submit(cfg, [path.name], fake, **authorization)[0]
    assert result['state'] == 'submitted' and result['node_placement']['state'] == 'pending'
    assert verified == [path]
    assert fake.operations() == ['pbs_target_probes', 'create_attempt', 'upload', 'pbs_target_probes', 'submit', 'jobs']
    assert len(uploads) == 1
    argv, = uploads
    names = tuple(row['name'] for row in manifest['inputs'])
    assert tuple(Path(src).name for src in argv[-len(names)-1:-1]) == names
    assert argv[-1] == 'fixture:' + remote.upload_dir(cfg, manifest) + '/'
    before, after = [call.steps for call in fake.calls if call.operation == 'pbs_target_probes']
    expected = ('identity', 'jobs', 'nodes')
    if site != 'basic':
        expected += ('own_jobs',)
    if site == 'empty-only':
        expected += ('queues',)
    assert before == expected and after == ('file_0', 'file_1', *expected)


@pytest.mark.parametrize('damage', ['hash-input', 'hash-script', 'new-load', 'new-login', 'metadata'])
def test_named_pbs_verifies_bytes_and_admission_after_upload(named_submission, monkeypatch, damage):
    cfg, path, manifest, fake, authorization = named_submission('basic', 'approval')
    cfg['resources']['max_committed_cores'] = 24
    original = fake.upload
    original_probe = fake.probe_reply

    def transfer(local, manifest, names):
        original(local, manifest, names)
        if damage.startswith('hash'):
            name = 'job.pbs' if damage == 'hash-script' else 'water.gjf'
            fake.files[name] = b'x' * len(fake.files[name])
        elif damage == 'new-load':
            fake.qstat = Result(stdout='Job Id: 999.fixture\n    Job_Owner = fixture@fixture\n'
                                       '    job_state = Q\n    Resource_List.nodes = 1:ppn=1\n')
        elif damage == 'new-login':
            fake.identity = Result(stdout='another\n')

    def probe(command, step):
        if damage == 'metadata' and step == 'file_1':
            return Result(stdout='2\nnot-a-digest\n')
        return original_probe(command, step)

    monkeypatch.setattr(fake, 'upload', transfer)
    monkeypatch.setattr(fake, 'probe_reply', probe)
    with pytest.raises(ValueError, match='hash mismatch|Core limit changed|login account changed|Invalid remote hash'):
        submit.submit(cfg, [path.name], fake, **authorization)
    assert 'submit' not in fake.operations()
    assert (path / '.submit-claim').is_file() and state.read(path)['state'] == 'failed_presubmit'


@pytest.mark.parametrize('conflict', ['file', 'directory', 'broken-link', 'staging-link', None])
def test_remote_publication_never_overwrites_after_precheck(targeted, conflict):
    cfg, args = targeted
    manifest = attempt.prepare(cfg, **args)
    Path(cfg['remote']['allowed_root']).mkdir()
    names = tuple(row['name'] for row in manifest['inputs'])

    def execute(command, functions=''):
        return subprocess.run(['/bin/sh', '-c', functions + command.text], text=True, capture_output=True)

    create = remote.create_attempt(cfg, manifest, uploaded=names)
    assert execute(create).returncode == 0
    staging = Path(remote.upload_dir(cfg, manifest))
    assert staging.stat().st_mode & 0o777 == 0o700
    assert execute(create).returncode != 0
    for name in names:
        (staging / name).write_bytes(name.encode())
    target = staging.parent / 'water.gjf'
    if conflict == 'file':
        target.write_bytes(b'keep')
    elif conflict == 'directory':
        target.mkdir()
    elif conflict == 'broken-link':
        target.symlink_to(staging.parent / 'missing')
    elif conflict == 'staging-link':
        (staging / 'water.gjf').unlink()
        (staging / 'water.gjf').symlink_to(staging / 'job.pbs')
    functions = """qsub() { test "$*" = "job.pbs" || return 99; printf '123.fixture\\n'; }
"""
    if sys.platform == 'darwin':
        # BSD ln lacks -T. Exercise the same no-clobber link syscall locally.
        link = 'import os, sys; os.link(sys.argv[1], sys.argv[2], follow_symlinks=False)'
        programs = shlex.join([sys.executable, '-c', link])
        functions += 'ln() { test "$1 $2" = "-PT --" && ' + programs + ' "$3" "$4"; }\n'
    response = execute(remote.submit(cfg, manifest, uploaded=names), functions)
    if conflict is None:
        assert (response.returncode, response.stdout) == (0, '123.fixture\n')
        assert os.path.samefile(target, staging / 'water.gjf')
    else:
        assert (response.returncode, response.stdout) == (73, remote.UPLOAD_PUBLICATION_FAILED)
        if conflict == 'file':
            assert target.read_bytes() == b'keep'
        elif conflict == 'directory':
            assert list(target.iterdir()) == []
        elif conflict == 'broken-link':
            assert target.is_symlink() and not target.exists()
        else:
            assert not target.exists()
