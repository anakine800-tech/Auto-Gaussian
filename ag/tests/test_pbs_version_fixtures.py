"""Sanitized captures retain actual client streams and server output layout."""
import json
from pathlib import Path
import subprocess

import pytest
from ag import pbs, remote
from ag.transport import SSHTransport
from test_core import cfg

FIXTURES = Path(__file__).parent / 'fixtures/pbs_versions'


def capture(version, kind):
    return json.loads((FIXTURES / f'torque-{version}-{kind}.json').read_text())


@pytest.mark.parametrize(('version', 'stream', 'warning'), [
    ('6.1.0', 'stderr', False), ('6.1.2', 'stdout', False), ('4.2.10', 'stderr', True),
])
def test_actual_version_streams_and_wrapped_server(version, stream, warning):
    client = capture(version, 'client')
    parsed = pbs.parse_evidence_version(client['stdout'], client['stderr'], client['returncode'])
    assert parsed['version'] == version and parsed['source_stream'] == stream
    assert bool(parsed.get('known_warnings')) is warning
    server = capture(version, 'server')
    remaining, warnings = pbs.split_known_ssh_warning(server['stderr'])
    assert server['returncode'] == 0 and remaining == ''
    assert bool(warnings) is warning
    result = pbs.parse_evidence_server(server['stdout'])
    assert result['version'] == version
    assert 'state_count' in result['attributes']


def test_same_server_label_does_not_identify_a_connection():
    from ag.config import cluster_identity
    first = pbs.parse_evidence_server(capture('6.1.2', 'server')['stdout'])
    second = pbs.parse_evidence_server(capture('4.2.10', 'server')['stdout'])
    assert first['server'] == second['server']
    common = {'scheduler': 'pbs', 'ssh': {'config_file': '/fixture/config', 'host': 'entry-one'}}
    another = dict(common, ssh=dict(common['ssh'], host='entry-two'))
    assert cluster_identity(common) != cluster_identity(another)


@pytest.mark.parametrize('diagnostic', [
    'Warning: synthetic diagnostic\n', 'Permission denied\n',
    pbs.KNOWN_SSH_PQ_WARNING.replace('algorithm.', 'algorithm!'),
    pbs.KNOWN_SSH_PQ_WARNING + 'Warning: synthetic diagnostic\n',
    pbs.KNOWN_SSH_PQ_WARNING + pbs.KNOWN_SSH_PQ_WARNING,
])
def test_other_or_mixed_warnings_remain_errors(diagnostic):
    value = capture('6.1.0', 'client')
    with pytest.raises(ValueError):
        pbs.parse_evidence_version('', diagnostic + value['stderr'], 0)


def test_known_warning_never_hides_nonzero_return():
    value = capture('4.2.10', 'client')
    with pytest.raises(ValueError):
        pbs.parse_evidence_version(value['stdout'], value['stderr'], 255)


@pytest.mark.parametrize('version', ['6.1.0', '6.1.2', '4.2.10'])
def test_transport_preserves_normal_version_and_exact_warning(cfg, monkeypatch, version):
    value = capture(version, 'client')
    calls = []
    def execute(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, value['returncode'], value['stdout'], value['stderr'])
    monkeypatch.setattr('ag.transport.subprocess.run', execute)
    transport = SSHTransport(cfg, read_only=True)
    result = transport.run(remote.pbs_evidence_version())
    assert len(calls) == 1
    parsed = pbs.parse_evidence_version(result.stdout, result.stderr, result.returncode)
    assert parsed['version'] == version
    assert result.stderr == value['stderr']
