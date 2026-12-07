"""Offline coverage for checkpoint export; all checkpoints and jobs are synthetic."""
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import pytest
from ag import attempt, cli, confirm, formchk, remote, state, submission, submit
from ag.transport import Result
from test_core import Fake, cfg, prepared
from test_node_targeting import targeted
from test_parent_chk import CheckpointFake, parent


CHECKPOINT = b'synthetic water checkpoint'
DIGEST = sha256(CHECKPOINT).hexdigest()


def prepare_conversion(cfg, parent, **overrides):
    source = parent[1]
    options = dict(study_name=source['study_id'], template='formchk', input_path=None,
                   tier='mini', walltime='00:05:00', label='export',
                   method_basis='Synthetic checkpoint export',
                   params={formchk.SHA_PARAMETER: DIGEST},
                   parents=[dict(attempt_id=source['attempt_id'], relation='checkpoint_export')],
                   parent_chk=source['attempt_id'] + ':water.chk')
    manifest = attempt.prepare(cfg, **(options | overrides))
    return attempt.find(cfg, manifest['attempt_id']), manifest


@pytest.mark.parametrize('source_state', ['finished', 'cancelled'])
def test_freeze_formchk_source(cfg, parent, source_state):
    original = state.read(parent[0])
    (parent[0] / 'status.json').write_text(json.dumps(dict(original, state=source_state)))
    path, m = prepare_conversion(cfg, parent)
    files = attempt.verified_files(cfg, path, m)
    assert set(files) == {formchk.INPUT, 'job.pbs'}
    assert json.loads(files[formchk.INPUT]) == dict(
        m['parent_chk'], parent_bundle_sha256=parent[1]['bundle_sha256'], sha256=DIGEST)
    assert f'expected_chk={DIGEST}'.encode() in files['job.pbs']
    subprocess.run(['sh', '-n'], input=files['job.pbs'], check=True)
    assert m['science']['route'] == 'formchk parent.chk parent.fchk'
    assert m['science']['charge'] == parent[1]['science']['charge']
    assert remote.output_names(m) == ['formchk.out', 'job.pbs.out', 'parent_fchk.zip']

    # A coherent rehash of tampered template bytes must still fail re-rendering.
    files['job.pbs'] += b'# altered\n'
    (path / 'inputs/job.pbs').write_bytes(files['job.pbs'])
    m['inputs'], m['bundle_sha256'] = attempt.bundle(files)
    with pytest.raises(ValueError, match='reviewed template'):
        attempt.verified_files(cfg, path, m)


@pytest.mark.parametrize('override, message', [
    ({'parent_chk': None}, 'requires PBS and --parent-chk'),
    ({'input_path': 'arbitrary'}, 'without --input'),
    ({'params': {}}, 'requires --param'),
    ({'params': {formchk.SHA_PARAMETER: 'not-a-sha'}}, 'Unsupported value'),
    ({'params': {'--command': 'formchk'}}, 'Unsupported template parameter'),
])
def test_formchk_refuses_other_inputs(cfg, parent, override, message):
    before = list(parent[0].parent.iterdir())
    with pytest.raises(ValueError, match=message):
        prepare_conversion(cfg, parent, **override)
    assert list(parent[0].parent.iterdir()) == before


def test_formchk_refuses_running_parent(cfg, parent):
    record = dict(state.read(parent[0]), state='running')
    (parent[0] / 'status.json').write_text(json.dumps(record))
    with pytest.raises(ValueError, match='finished or fetched'):
        prepare_conversion(cfg, parent)


@pytest.mark.parametrize('blocker', ['scheduler', 'sha256'])
def test_cancelled_source_checked_before_remote_writes(cfg, parent, monkeypatch, blocker):
    record = dict(state.read(parent[0]), state='cancelled')
    (parent[0] / 'status.json').write_text(json.dumps(record))
    params = {formchk.SHA_PARAMETER: '0' * 64} if blocker == 'sha256' else {formchk.SHA_PARAMETER: DIGEST}
    p, m = prepare_conversion(cfg, parent, params=params)
    fake = CheckpointFake(cfg, parent[1])
    if blocker == 'scheduler':
        fake.qstat = Result(stdout='Job Id: 42.fixture\n    Job_Owner = fixture@fixture\n'
                                    '    job_state = C\n    Resource_List.nodes = 1:ppn=8\n')
    monkeypatch.setattr(confirm, 'confirm', lambda *_: pytest.fail('confirmation before source checks'))
    with pytest.raises(ValueError, match='still present' if blocker == 'scheduler' else 'differs from the frozen checkpoint'):
        submit.submit(cfg, [p.name], fake)
    assert not (p / '.submit-claim').exists()
    assert not Path(remote.attempt_dir(cfg, m)).exists()
    assert set(fake.operations()) <= {'pbs_inventory', 'parent_chk_metadata', 'parent_chk_environment'}


def test_formchk_named_pbs_preserves_node_binding(targeted):
    cfg, options = targeted
    cfg['allowed_templates'] = ['gaussian', 'formchk']
    source = options['input_path']
    source.write_text('%chk=water.chk\n' + source.read_text())
    m = attempt.prepare(cfg, **options)
    p = attempt.find(cfg, m['attempt_id'])
    state.write(p, 'submitting')
    submission.record(p, m, '42.fixture')
    state.write(p, 'submitted', job_id=submission.qualified(m, '42.fixture'))
    state.write(p, 'cancelled')
    with pytest.raises(ValueError, match='node'):
        prepare_conversion(cfg, (p, m))
    child, frozen = prepare_conversion(cfg, (p, m), target_node='compute-a', node_fraction='1/4')
    script = attempt.verified_files(cfg, child, frozen)['job.pbs']
    assert b'#PBS -l nodes=compute-a:ppn=12' in script
    assert script.index(b'Named-node launch guard') < script.index(b'ag_convert_checkpoint')
    assert frozen['cores'] == 12 and frozen['mem_gb'] == 24


def test_cli_fetch_publishes_formchk_zip_and_skips_facts(cfg, parent, monkeypatch, capsys):
    p, m = prepare_conversion(cfg, parent)
    state.write(p, 'submitting')
    submission.record(p, m, '43.fixture')
    state.write(p, 'submitted', job_id=submission.qualified(m, '43.fixture'))
    state.write(p, 'finished')
    fake = Fake(cfg)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('parent.fchk', b'formatted fixture')
    fake.files.update({'formchk.out': b'AG_FORMCHK_COMPLETE\n',
                       'job.pbs.out': b'', 'parent_fchk.zip': buffer.getvalue()})
    monkeypatch.setattr(cli, 'load_config', lambda *_: cfg)
    monkeypatch.setattr('ag.transport.SSHTransport', lambda *_a, **_kw: fake)
    assert cli.main(['fetch', p.name, '--json']) == 0
    assert json.loads(capsys.readouterr().out)['facts']['reason'] == 'checkpoint-conversion'
    with zipfile.ZipFile(p / 'outputs/parent_fchk.zip') as archive:
        assert archive.read('parent.fchk') == b'formatted fixture'
    assert not (p / 'facts.json').exists()


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='PBS program uses GNU realpath and ln')
@pytest.mark.parametrize('mode', ['success', 'bad-checkpoint', 'converter-error', 'existing-archive'])
def test_rendered_converter_runs_and_never_overwrites(cfg, parent, mode):
    # The CI PATH can contain the real user's bin directories.
    system_path = os.defpath
    if not all(shutil.which(tool, path=system_path) for tool in ('zip', 'unzip', 'sha256sum')):
        pytest.skip('ZIP, unzip and sha256sum required for local shell test')
    p, m = prepare_conversion(cfg, parent)
    work = Path(remote.attempt_dir(cfg, m))
    work.mkdir(parents=True)
    exe = Path(cfg['programs']['gaussian']['g16root']) / 'formchk'
    exe.parent.mkdir()
    exe.write_text('#!/bin/sh\n' + ('exit 19\n' if mode == 'converter-error'
                                   else "printf 'formatted fixture' > \"$2\"\n"))
    exe.chmod(0o700)
    original = b'wrong checkpoint' if mode == 'bad-checkpoint' else CHECKPOINT
    (work / 'parent.chk').write_bytes(original)
    target = work / 'parent_fchk.zip'
    if mode == 'existing-archive':
        target.write_bytes(b'keep existing')
    env = dict(os.environ, PATH=system_path, PBS_O_WORKDIR=str(work), PBS_JOBID='43.fixture')
    cmd = ['sh', str(p / 'inputs/job.pbs')]
    result = subprocess.run(cmd, env=env, capture_output=True, check=False)
    assert (work / 'parent.chk').read_bytes() == original
    if mode == 'existing-archive':
        assert result.returncode == 44 and target.read_bytes() == b'keep existing'
        return
    receipt = json.loads((work / 'ag-exit.json').read_bytes())
    assert result.returncode == receipt['returncode'] == {'success': 0, 'bad-checkpoint': 45, 'converter-error': 19}[mode]
    if mode == 'success':
        with zipfile.ZipFile(target) as archive:
            assert archive.namelist() == ['parent.fchk']
            assert archive.read('parent.fchk') == b'formatted fixture'
        before = target.read_bytes()
        assert subprocess.run(cmd, env=env, capture_output=True, check=False).returncode != 0
        assert target.read_bytes() == before
    else:
        assert not target.exists()
