"""Offline coverage of scheduler receipt publication and frozen-script compatibility."""

import json
import os
import re
import stat
from string import Template
import subprocess

import pytest

from ag import attempt, config, render, status
from ag.transport import Result
from test_completion import use_gnu_ln_fixture
from test_core import cfg, prepared
from test_slurm import multi, prepare


DIRECT_REDIRECT = re.compile(r'>\s*["\x27]?(?:\./)?ag-(?:start|exit)\.json\b')
RECEIPTS = ('ag-start.json', 'ag-exit.json')


@pytest.mark.parametrize('program, scheduler', [
    ('gaussian', 'pbs'), ('gaussian-cp', 'pbs'), ('xtb', 'pbs'), ('crest', 'pbs'),
    ('formchk', 'pbs'), ('multiwfn', 'pbs'), ('gaussian', 'slurm'),
    ('gaussian-cp', 'slurm'), ('xtb', 'slurm'), ('crest', 'slurm'),
])
def test_new_scripts_share_the_atomic_guard(multi, prepared, program, scheduler):
    _, original = prepared
    cluster = 'default' if scheduler == 'pbs' else 'batch'
    multi['clusters']['default']['programs']['multiwfn'] = '/fixture/Multiwfn'
    manifest = dict(original, cluster=cluster, scheduler=scheduler, template=program)
    if program == 'formchk':
        from ag.formchk import SHA_PARAMETER
        manifest['template_params'] = {SHA_PARAMETER: '1' * 64}
    if program == 'multiwfn':
        manifest['science'] = {'n_frames': 1, 'nci': {'analysis': 'igm', 'grid': 'low', 'fragments': [{}, {}]}}
    script = render.render(multi, manifest, 'fixture.gjf')
    assert not DIRECT_REDIRECT.search(script)
    assert 'ln -PT -- "$ag_temp" "./$ag_receipt"' in script
    assert 'ag_publish_receipt ag-start.json' in script
    assert 'ag_publish_receipt ag-exit.json' in script
    assert subprocess.run(['/bin/sh', '-n'], input=script, text=True).returncode == 0


def test_named_script_keeps_the_node_guard_and_uses_atomic_receipts(cfg, prepared):
    _, m = prepared
    m = dict(m, tier='custom', node_target={'name': 'node-fixture', 'slots': 16, 'fraction': None,
                                           'queue': 'batch', 'manual_node': True})
    script = render.render(cfg, m, 'water.gjf')
    assert script.index('# Named-node launch guard') < script.index('ag_publish_receipt() (')
    assert not DIRECT_REDIRECT.search(script)


def test_only_live_templates_are_checked_for_direct_redirection():
    for path in render.TEMPLATES.iterdir():
        if path.suffix in ('.pbs', '.slurm', '.sh'):
            assert not DIRECT_REDIRECT.search(path.read_text()), path.name


@pytest.fixture
def receipt_writer(tmp_path):
    binary = tmp_path / 'bin'
    binary.mkdir()
    use_gnu_ln_fixture(binary)
    functions = (render.TEMPLATES / '_guard.sh').read_text().partition('ag_publish_receipt() (')[2]
    return binary, Template('ag_publish_receipt() (' + functions)


def shell_run(tmp_path, receipt_writer, shell, job_key, body, before=''):
    binary, functions = receipt_writer
    receipt_key = 'PBS_JOBID' if job_key == 'PBS_JOBID' else 'job_id'
    script = functions.substitute(receipt_job_key=receipt_key, jobid_variable=job_key)
    return subprocess.run([shell], cwd=tmp_path,
                          env=dict(os.environ, PATH=str(binary) + os.pathsep + os.defpath,
                                   **{job_key: '123.fixture' if job_key == 'PBS_JOBID' else '123'}),
                          input=f'set -euC\numask 0027\n{before}\n{script}\n{body}\n',
                          capture_output=True, text=True, timeout=5)


@pytest.mark.parametrize('shell,job_key', [('/bin/sh', 'PBS_JOBID'), ('/bin/bash', 'SLURM_JOB_ID')])
def test_complete_receipts_keep_program_exit_code_and_mode(tmp_path, receipt_writer, shell, job_key):
    result = shell_run(tmp_path, receipt_writer, shell, job_key, "ag_run sh -c 'exit 9'")
    assert result.returncode == 9, result.stderr
    assert not list(tmp_path.glob('.ag-*.tmp.*'))
    job_field, job_id = ('PBS_JOBID', '123.fixture') if job_key == 'PBS_JOBID' else ('job_id', '123')
    manifest = {'scheduler': 'pbs' if job_key == 'PBS_JOBID' else 'slurm'}
    for name in RECEIPTS:
        final = tmp_path / name
        assert stat.S_IMODE(final.stat().st_mode) == 0o640
        raw = final.read_text()
        fields = status._receipt(manifest, name, job_id, Result(stdout=raw))
        assert fields[job_field] == job_id
        assert set(fields) == ({job_field, 'started_at'} if name == RECEIPTS[0]
                               else {job_field, 'finished_at', 'returncode'})
    assert json.loads((tmp_path / RECEIPTS[1]).read_text())['returncode'] == 9


@pytest.mark.parametrize('name', RECEIPTS)
def test_partial_write_never_publishes_a_final_receipt(tmp_path, receipt_writer, name):
    fail_printf = f"""printf() {{
        command printf '{{"partial":'
        test ! -e {name} || return 42
        return 28
    }}"""
    result = shell_run(tmp_path, receipt_writer, '/bin/sh', 'PBS_JOBID',
                       f'ag_publish_receipt {name} ignored', before=fail_printf)
    assert result.returncode == 28
    assert not (tmp_path / name).exists()
    assert not list(tmp_path.glob('.ag-*.tmp.*'))


@pytest.mark.parametrize('destination', ['file', 'directory', 'symlink'])
def test_publication_refuses_a_path_created_after_the_write(tmp_path, receipt_writer, destination):
    create = {'file': "command printf 'existing' > \"$4\"",
              'directory': 'mkdir "$4"',
              'symlink': '/bin/ln -s missing "$4"'}[destination]
    late_destination = f"""ln() {{
        {create}
        command ln "$@"
    }}"""
    result = shell_run(tmp_path, receipt_writer, '/bin/sh', 'PBS_JOBID',
                       "ag_publish_receipt ag-start.json '%s' complete", before=late_destination)
    assert result.returncode != 0
    final = tmp_path / 'ag-start.json'
    if destination == 'file':
        assert final.read_text() == 'existing'
    elif destination == 'directory':
        assert not list(final.iterdir())
    else:
        assert os.readlink(final) == 'missing'
    assert not list(tmp_path.glob('.ag-*.tmp.*'))


@pytest.mark.parametrize('name', RECEIPTS)
def test_status_still_rejects_partial_json(name):
    with pytest.raises(ValueError, match='Invalid or incomplete completion receipt'):
        status._receipt({'scheduler': 'pbs'}, name, '123.fixture',
                        Result(stdout='{"PBS_JOBID":"123.fixture",'))


@pytest.mark.parametrize('cluster', ['default', 'batch'])
def test_pre_t258_frozen_bytes_still_pass_exact_verification(multi, tmp_path, cluster):
    path, manifest = prepare(multi, tmp_path, cluster)
    name = 'job.pbs' if cluster == 'default' else 'job.slurm'
    files = attempt.input_files(path)
    selected = config.select_cluster(multi, cluster)
    original = render._render(selected, manifest, 'water.gjf', '_guard-pre-t258.txt').encode()
    assert files[name] != original
    files[name] = original
    inputs, digest = attempt.bundle(files)
    frozen = dict(manifest, inputs=inputs, bundle_sha256=digest)
    (path / 'inputs' / name).write_bytes(original)
    (path / 'manifest.json').write_text(json.dumps(frozen))
    assert attempt.verified_files(multi, path, frozen) == files
    attempt.recheck_submission(multi, path, frozen, files)

    files[name] = original + b'exit 0\n'
    inputs, digest = attempt.bundle(files)
    (path / 'inputs' / name).write_bytes(files[name])
    with pytest.raises(ValueError, match='differs from current reviewed template'):
        attempt.verified_files(multi, path, dict(frozen, inputs=inputs, bundle_sha256=digest))
