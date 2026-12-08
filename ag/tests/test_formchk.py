"""Offline coverage for checkpoint export; all checkpoints and jobs are synthetic."""
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import subprocess
import sys
import zipfile

import pytest
from ag import attempt, cli, confirm, formchk, remote, state, submission, submit
from ag.render import TEMPLATES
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


def fchk_field(label, descriptor):
    return f'{label:40s}   {descriptor}\n'


FCHK = 'Synthetic water\nSP        RTEST                         TestBasis\n' + ''.join((
    fchk_field('Number of atoms', 'I                3'),
    fchk_field('Charge', 'I                0'),
    fchk_field('Multiplicity', 'I                1'),
    fchk_field('Atomic numbers', 'I   N=           3'),
    '  8  1  1\n',
    fchk_field('Current cartesian coordinates', 'R   N=           9'),
    '  0.0  0.0  0.0  0.0  0.0\n  1.0  0.0  1.0  0.0\n',
    fchk_field('SCF Energy', 'R   -7.500000000000000D+01'),
    fchk_field('Total Energy', 'R   -7.520000000000000E+01'),
    fchk_field('Alpha Orbital Energies', 'R   N=           3'),
    '  -2.0  0.1  0.2\n',
))


@pytest.fixture
def validate_fchk():
    return runpy.run_path(str(TEMPLATES / 'formchk_validate.py'))['validate']


def test_validate_complete_fchk(validate_fchk):
    validate_fchk(io.StringIO(FCHK))


@pytest.mark.parametrize(('fchk', 'error'), [
    ('placeholder\n', 'header'),
    (FCHK.replace(fchk_field('SCF Energy', 'R   -7.500000000000000D+01'), ''), 'missing.*SCF Energy'),
    (FCHK.replace('-7.520000000000000E+01', 'Infinity'), 'Total Energy'),
    (FCHK.replace('-7.500000000000000D+01', 'NaN'), 'SCF Energy'),
    (FCHK + fchk_field('Charge', 'I                0'), 'repeated.*Charge'),
    (FCHK.replace(fchk_field('Multiplicity', 'I                1'),
                  fchk_field('Multiplicity', 'R                1')), 'Multiplicity'),
    (FCHK.replace(fchk_field('Number of atoms', 'I                3'),
                  fchk_field('Number of atoms', 'I                2')), 'counts disagree'),
    (FCHK.replace('  1.0  0.0  1.0  0.0\n', '  1.0  0.0  1.0\n'), 'Current cartesian coordinates'),
    (FCHK.replace('  -2.0  0.1  0.2\n', '  -2.0  0.1\n'), 'Alpha Orbital Energies'),
])
def test_reject_invalid_fchk(validate_fchk, fchk, error):
    with pytest.raises(ValueError, match=error):
        validate_fchk(io.StringIO(fchk))


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='PBS program uses GNU realpath and ln')
@pytest.mark.parametrize(('mode', 'expected_code'), [
    ('success', 0), ('rewrites-private-copy', 0), ('bad-checkpoint', 45),
    ('converter-error', 19), ('bad-fchk', 44), ('bad-archive', None), ('existing-archive', 44),
])
def test_rendered_converter_runs_and_never_overwrites(cfg, parent, tmp_path, mode, expected_code):
    # The CI PATH can contain the real user's bin directories.
    system_path = os.defpath
    if not all(shutil.which(tool, path=system_path) for tool in ('python3', 'zip', 'unzip', 'sha256sum')):
        pytest.skip('python3, ZIP, unzip and sha256sum required for local shell test')
    p, m = prepare_conversion(cfg, parent)
    work = Path(remote.attempt_dir(cfg, m))
    work.mkdir(parents=True)
    source = CheckpointFake(cfg, parent[1])
    copied = source.run(remote.copy_parent_chk(cfg, parent[1], m))
    assert copied.returncode == 0
    private = work / 'parent.chk'
    assert private.read_bytes() == source.source.read_bytes() == CHECKPOINT
    assert not private.samefile(source.source)

    generated_fchk = 'incomplete FCHK' if mode == 'bad-fchk' else FCHK
    converter = tmp_path / 'fake-converter.fchk'
    converter.write_text(generated_fchk)
    fake = '#!/bin/sh\n'
    if mode == 'converter-error':
        fake += 'exit 19\n'
    if mode == 'rewrites-private-copy':
        fake += 'printf "%s" "rewritten checkpoint" > "$1" || exit\n'
    fake += f'cat {shlex.quote(str(converter))} > "$2"\n'
    exe = Path(cfg['programs']['gaussian']['g16root']) / 'formchk'
    exe.parent.mkdir()
    exe.write_text(fake)
    exe.chmod(0o700)
    expected_copy = CHECKPOINT
    if mode == 'rewrites-private-copy':
        expected_copy = b'rewritten checkpoint'
    if mode == 'bad-checkpoint':
        expected_copy = b'wrong checkpoint'
        private.write_bytes(expected_copy)
    if mode == 'bad-archive':
        bin_dir = tmp_path / 'fake-bin'
        bin_dir.mkdir()
        bad_zip = bin_dir / 'zip'
        bad_zip.write_text('#!/bin/sh\nprintf invalid > "$3"\n')
        bad_zip.chmod(0o700)
        system_path = str(bin_dir) + os.pathsep + system_path
    target = work / 'parent_fchk.zip'
    if mode == 'existing-archive':
        target.write_bytes(b'keep existing')

    env = dict(os.environ, PATH=system_path, PBS_O_WORKDIR=str(work), PBS_JOBID='43.fixture')
    cmd = ['sh', str(p / 'inputs/job.pbs')]
    result = subprocess.run(cmd, env=env, capture_output=True, check=False)
    assert source.source.read_bytes() == CHECKPOINT
    assert private.read_bytes() == expected_copy
    if mode == 'existing-archive':
        assert result.returncode == expected_code and target.read_bytes() == b'keep existing'
        return
    receipt = json.loads((work / 'ag-exit.json').read_bytes())
    detail = (work / 'formchk.out').read_text()
    assert result.returncode == receipt['returncode'], detail
    if expected_code is None:
        assert result.returncode != 0, detail
    else:
        assert result.returncode == expected_code, detail
    if expected_code == 0:
        assert 'AG_FORMCHK_COMPLETE' in detail
        with zipfile.ZipFile(target) as archive:
            assert archive.namelist() == ['parent.fchk']
            assert archive.read('parent.fchk') == FCHK.encode()
        before = target.read_bytes()
        assert subprocess.run(cmd, env=env, capture_output=True, check=False).returncode != 0
        assert target.read_bytes() == before
    else:
        assert 'AG_FORMCHK_COMPLETE' not in detail
        assert not target.exists()
