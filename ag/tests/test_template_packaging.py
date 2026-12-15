"""Build and exercise the release archives using only the local build backend."""
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from zipfile import ZipFile

from ag import render


def _run_python(cwd, code, *args, stdin=None):
    # Drop the bootstrap's checkout path and unused import paths (such as a missing stdlib zip).
    isolate = '''
from pathlib import Path
import sys

checkout = Path(sys.argv.pop(1))
sys.path[:] = [str(Path.cwd()), *(entry for entry in sys.path
                                 if not Path(entry).resolve().is_relative_to(checkout)
                                 and Path(entry).exists())]
'''
    checkout = Path(__file__).resolve().parents[2]
    result = subprocess.run([sys.executable, '-c', isolate + code, str(checkout), *args], cwd=cwd,
                            input=stdin, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _build(project, dist, hook):
    _run_python(project, '''
# ag is pure Python. Keep distutils' CPython-source probe inside the build directory,
# including when the interpreter's venv was created from a Conda install under HOME.
sys._home = str(Path.cwd())
from setuptools import build_meta

getattr(build_meta, sys.argv[1])(sys.argv[2])
''', hook, str(dist))


def test_template_packaging(tmp_path):
    project = Path(__file__).resolve().parents[1]
    templates = project / 'templates'
    assert render.TEMPLATES == templates
    expected = {path.relative_to(templates).as_posix(): sha256(path.read_bytes()).hexdigest()
                for path in templates.rglob('*') if path.is_file()}
    assert len(expected) == 22

    # Build from a disposable source tree so setuptools leaves no checkout artifacts.
    source = tmp_path / 'source'
    shutil.copytree(templates, source / 'templates')
    shutil.copytree(project / 'src/ag', source / 'src/ag',
                    ignore=shutil.ignore_patterns('__pycache__'))
    shutil.copyfile(project / 'pyproject.toml', source / 'pyproject.toml')
    dist = tmp_path / 'dist'
    dist.mkdir()
    _build(source, dist, 'build_sdist')
    sdist, = dist.glob('*.tar.gz')
    unpacked = tmp_path / 'unpacked'
    sdist_name = sdist.name.removesuffix('.tar.gz')
    prefix = sdist_name + '/templates/'
    with tarfile.open(sdist) as archive:
        hashes = {member.name.removeprefix(prefix): sha256(archive.extractfile(member).read()).hexdigest()
                  for member in archive if member.isfile() and member.name.startswith(prefix)}
        assert hashes == expected
        archive.extractall(unpacked, filter='data')

    _build(unpacked / sdist_name, dist, 'build_wheel')
    wheel, = dist.glob('*.whl')
    installed = tmp_path / 'runtime' / 'src'
    # A plausible source-layout directory without the guard must not shadow the wheel.
    (installed.parent / 'templates').mkdir(parents=True)
    prefix = 'ag/templates/'
    with ZipFile(wheel) as archive:
        hashes = {name.removeprefix(prefix): sha256(archive.read(name)).hexdigest()
                  for name in archive.namelist() if name.startswith(prefix) and not name.endswith('/')}
        assert hashes == expected
        archive.extractall(installed)

    cases = _render_cases()
    frozen = render._render(*cases[0], '_guard-pre-t258.txt')
    assert frozen != render.render(*cases[0])
    result = json.loads(_run_python(installed, '''
import json
from ag import render

cases, frozen = json.load(sys.stdin)
frozen = frozen.encode()
assert isinstance(render.TEMPLATES, Path)
print(json.dumps({
    'module': str(Path(render.__file__).resolve()),
    'templates': str(render.TEMPLATES),
    'scripts': [render.render(*case) for case in cases],
    'historical_match': render.matches_script(*cases[0], frozen),
    'altered_match': render.matches_script(*cases[0], frozen + b'# altered\\n'),
}))
''', stdin=json.dumps((cases, frozen))))
    assert Path(result['module']) == installed / 'ag/render.py'
    assert Path(result['templates']) == installed / 'ag/templates'
    assert [script.encode() for script in result['scripts']] == [
        render.render(*case).encode() for case in cases]
    assert result['historical_match']
    assert not result['altered_match']


def _render_cases():
    cfg = {'remote': {'ag_root': '/fixture/ag'},
           'programs': {'gaussian': {'g16root': '/fixture/gaussian'},
                        'multiwfn': '/fixture/Multiwfn'},
           'scheduler': {'queue': 'batch'}}
    manifest = {'study_id': 'fixture', 'attempt_id': 'fixture-001',
                'pbs_job_name': 'fixture-001', 'remote_dir': 'fixture/fixture-001',
                'template': 'gaussian', 'template_params': {}, 'scheduler': 'pbs',
                'cores': 4, 'mem_gb': 8, 'walltime': '00:05:00'}
    return [
        (cfg, manifest, 'water.gjf'),
        (dict(cfg, scheduler='slurm'), dict(manifest, scheduler='slurm'), 'water.gjf'),
        (cfg, dict(manifest, template='multiwfn', science={
            'n_frames': 1, 'nci': {'analysis': 'igm', 'grid': 'low', 'fragments': [{}, {}]}}),
         'ensemble.xyz'),
        (cfg, dict(manifest, template='formchk', template_params={'--source-sha256': 'a' * 64}),
         'formchk.json'),
    ]
