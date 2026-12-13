"""T252 regression with synthetic studies, snapshots and scheduler transports."""
from argparse import ArgumentTypeError
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path

import pytest

from ag import (approval, attempt, cli, clusters, config, confirm, facts, graph, monitor,
                node_targeting, render, route, state, status, study, submit)
from ag.transport import Result
from test_core import INPUT, cfg
from test_multiwfn_template import nci_cfg, prepare_nci
from test_node_targeting import TargetFake, nodes, snapshot, targeted
from test_pbs_remaining_nodes import allocation, publish, remaining
from test_slurm import SlurmFake, multi


def arguments(cfg, tmp_path):
    study.init(cfg, 'study-42')
    source = tmp_path / 'water.gjf'
    source.write_text(INPUT.split('%chk=', 1)[1].split('\n', 1)[1])
    return dict(study_name='study-42', template='gaussian', input_path=source, tier='simple',
                label='start-999-label', walltime='00:30:00', method_basis='Synthetic Gaussian input')


def publish_named_pbs_node(selected):
    cached = monitor.empty_snapshot(selected, interval=60)
    cached.update(ok=True)
    cached['cluster']['nodes'] = node_targeting.strict_nodes(nodes(), [])
    monitor.publish(monitor.cache_dir(selected), cached)


def events(path, action):
    records = (path.parent.parent / 'journal.jsonl').read_text().splitlines()
    return [row['detail'] for row in map(json.loads, records)
            if row['action'] == action and row['attempt_id'] == path.name]


def test_sequence_numeric_listing_and_legacy_bytes(cfg, tmp_path, monkeypatch):
    args = arguments(cfg, tmp_path)
    root = study.locate(cfg, args['study_name'])
    for n in range(1, 998):
        (root / 'attempts' / f'.sequence-{n:03d}').touch()

    prepared = [attempt.prepare(cfg, **args) for _ in range(4)]
    paths = [attempt.find(cfg, m['attempt_id']) for m in prepared]
    names = [f"study-42-{n}-{args['label']}" for n in (998, 999, 1000, 1001)]
    assert [p.name for p in paths] == names
    assert all((root / 'attempts' / f'.sequence-{n}').is_file() for n in (998, 999, 1000, 1001))
    assert [a['attempt_id'] for a in attempt.all_attempts(cfg)] == names
    assert [a['attempt_id'] for a in attempt.all_attempts(cfg, 'study-42')] == names
    assert [p.name for p, _, _, _ in attempt.local_records(root.parent)] == names
    assert [node['attempt_id'] for node in graph.read_graph(root)['nodes']] == names
    monkeypatch.chdir(tmp_path)
    assert [facts.resolve_attempt(name, root, strict=True) for name in names] == paths
    assert sorted(['old-z', 'old-a', *names], key=lambda name: study.attempt_order('study-42', name)) == [
        'old-a', 'old-z', *names]
    legacy = (paths[0] / 'manifest.json').read_bytes()
    assert attempt.verified_files(cfg, paths[0], prepared[0]) == attempt.input_files(paths[0])
    assert (paths[0] / 'manifest.json').read_bytes() == legacy


@pytest.mark.parametrize(('overrides', 'expected'), [
    (dict(tier=None, cores=13, mem_gb=48), (13, 48, 26)),
    (dict(cores=13), (13, 12, 10)),
    (dict(tier=None, mem_gb=43), (8, 43, 16)),
])
def test_custom_resource_values_freeze_auto_link0(cfg, tmp_path, overrides, expected):
    args = arguments(cfg, tmp_path)
    if 'cores' not in overrides:
        cfg['resources']['default_tier'] = 'simple'
    original = args['input_path'].read_bytes()
    manifest = attempt.prepare(cfg, **(args | overrides))
    cores, memory, gaussian_mem = expected
    assert (manifest['tier'], manifest['cores'], manifest['mem_gb']) == ('custom', cores, memory)
    path = attempt.find(cfg, manifest['attempt_id'])
    files = attempt.verified_files(cfg, path, manifest)
    assert files['water.gjf'] == f'%nprocshared={cores}\n%mem={gaussian_mem}GB\n'.encode() + original
    assert f'#PBS -l mem={memory}gb\n'.encode() in files['job.pbs']
    assert args['input_path'].read_bytes() == original


@pytest.mark.parametrize(('override', 'message'), [
    (dict(cores=45), 'max_cores'),
    (dict(cores=True), 'positive integer'),
    (dict(mem_gb=0), 'positive integer'),
    (dict(mem_gb=121), 'pbs_max_mem_gb'),
])
def test_resource_limit_failure_leaves_attempt_sequence_available(cfg, tmp_path, override, message):
    args = arguments(cfg, tmp_path)
    with pytest.raises(ValueError, match=message):
        attempt.prepare(cfg, **(args | override))
    assert not list((study.locate(cfg, args['study_name']) / 'attempts').iterdir())


def test_pbs_memory_cap_is_configurable(cfg, tmp_path):
    args = arguments(cfg, tmp_path)
    cfg['resources']['pbs_max_mem_gb'] = 350
    config.validate_cluster(cfg)
    manifest = attempt.prepare(cfg, **(args | dict(cores=16, mem_gb=240)))
    path = attempt.find(cfg, manifest['attempt_id'])
    assert b'#PBS -l mem=240gb\n' in attempt.verified_files(cfg, path, manifest)['job.pbs']
    cfg['resources']['pbs_max_mem_gb'] = 72
    cfg['resources']['tiers']['complex']['mem_gb'] = 64
    config.validate_cluster(cfg)
    with pytest.raises(ValueError, match='pbs_max_mem_gb'):
        submit.preflight(cfg, [path.name])


def test_cli_pbs_custom_resources_replacement_and_template_bytes(targeted, tmp_path, monkeypatch, capsys):
    cfg, args = targeted
    previous = attempt.prepare(cfg, **args)
    source = tmp_path / 'custom.gjf'
    source.write_bytes(args['input_path'].read_bytes().split(b'\n', 2)[2])
    monkeypatch.setattr(cli, 'load_config', lambda: cfg)
    command = ['prepare', '--study', args['study_name'], '--template', 'gaussian',
               '--input', str(source), '--cores', '13', '--mem-gb', '47',
               '--walltime', '01:00:00', '--label', 'replacement', '--method-basis',
               'Synthetic Gaussian input', '--target-node', 'compute-a', '--replacement-of',
               previous['attempt_id'], '--json']
    assert cli.main(command) == 0
    manifest = json.loads(capsys.readouterr().out)
    path = attempt.find(cfg, manifest['attempt_id'])
    assert manifest['replacement_of'] == previous['attempt_id'] and manifest['parents'] == []
    assert events(path, 'prepare') == [dict(bundle_sha256=manifest['bundle_sha256'],
                                          replacement_of=previous['attempt_id'])]
    files = attempt.verified_files(cfg, path, manifest)
    script = files['job.pbs']
    assert b'#PBS -l nodes=compute-a:ppn=13\n#PBS -l mem=47gb\n' in script
    assert b'# AG target slots=48\n' in script
    assert script.index(b'Named-node launch guard') < script.index(b'mkdir -- "$scratch"')
    assert sha256(script).hexdigest() == next(r['sha256'] for r in manifest['inputs'] if r['name'] == 'job.pbs')
    assert files['custom.gjf'].startswith(b'%nprocshared=13\n%mem=26GB\n')
    study.init(cfg, 'other')
    with pytest.raises(ValueError, match='Replacement Attempt must belong to this study'):
        attempt.prepare(cfg, **(args | dict(study_name='other', replacement_of=previous['attempt_id'])))


@pytest.mark.parametrize('busy', [False, True])
def test_non_opted_in_pbs_manual_target_uses_guard_and_both_checks(cfg, tmp_path, monkeypatch, busy):
    args = arguments(cfg, tmp_path) | dict(target_node='compute-a')
    cfg['resources']['max_committed_cores'] = 64
    fake = TargetFake(cfg)
    monkeypatch.setattr(confirm, 'confirm', lambda _: True)
    if busy:
        fake.node_text = nodes(extra='    jobs = 0-47/834.fixture\n')
        fake.qstat = Result(stdout='Job Id: 834.fixture\n    Job_Name = synthetic\n    Job_Owner = peer@fixture\n'
                            '    job_state = R\n    Resource_List.nodes = compute-a:ppn=48\n'
                            '    exec_host = compute-a/0-47\n')
    snapshot(cfg, node_targeting.strict_nodes(fake.node_text, status.parse_jobs(fake.qstat.stdout)))
    if busy:
        first = attempt.prepare(cfg, **args)
        with pytest.raises(ValueError, match='Only 0 CPU slots remain'):
            submit.submit(cfg, [first['attempt_id']], fake)
        assert not (attempt.find(cfg, first['attempt_id']) / '.submit-claim').exists()
        fake.calls.clear()
    manifest = attempt.prepare(cfg, **args, allow_queue=busy)
    path = attempt.find(cfg, manifest['attempt_id'])
    assert manifest['node_target']['manual_node'] is True
    assert b'manual_node=true\n' in attempt.verified_files(cfg, path, manifest)['job.pbs']
    submit.submit(cfg, [path.name], fake)
    assert fake.operations().count('pbs_target_probes') == 2
    assert fake.operations().count('submit') == 1


def test_pbs_node_discovery_keeps_legacy_memory_ratio(targeted):
    cfg, args = targeted
    cfg['resources']['tiers']['general']['mem_gb'] = 51
    targets = node_targeting.candidates(cfg)['nodes']
    assert all(option['mem_gb'] == 2 * option['cores'] for row in targets for option in row['options'])
    selected = next(row for row in targets if row['name'] == args['target_node'])
    assert selected['options'][0]['tier'] is None
    manifest = attempt.prepare(cfg, **args)
    assert manifest['mem_gb'] == 51
    files = attempt.verified_files(cfg, attempt.find(cfg, manifest['attempt_id']), manifest)
    assert b'#PBS -l mem=51gb\n' in files['job.pbs']


@pytest.mark.parametrize('template', ['xtb', 'crest'])
def test_named_pbs_new_templates_keep_guard_and_explicit_resources(targeted, tmp_path, template):
    cfg, args = targeted
    source = tmp_path / 'water.xyz'
    source.write_text('3\nSynthetic water\nO 0.0 0.0 0.0\nH 0.0 0.0 1.0\nH 0.0 1.0 0.0\n')
    overrides = dict(input_path=source, template=template, tier=None, cores=3, mem_gb=1)
    manifest = attempt.prepare(cfg, **(args | overrides))
    path = attempt.find(cfg, manifest['attempt_id'])
    files = attempt.verified_files(cfg, path, manifest)
    assert files['water.xyz'] == source.read_bytes()
    script = files['job.pbs']
    assert b'#PBS -l nodes=compute-a:ppn=3\n#PBS -l mem=1gb\n' in script
    assert script.index(b'Named-node launch guard') < script.index(b'mkdir -- "$scratch"')


def test_pbs_peer_denial_blocks_explicit_node_without_local_policy(targeted):
    cfg, args = targeted
    primary = {k: deepcopy(v) for k, v in cfg.items() if k not in ('local', '_config_dir')}
    alias = {k: deepcopy(v) for k, v in primary.items() if k != 'node_targeting'}
    entries = dict(local=cfg['local'], _config_dir=cfg['_config_dir'], clusters={'default': primary, 'alias': alias})
    selected = config.select_cluster(entries, 'alias')
    publish_named_pbs_node(selected)
    request = args | dict(cluster='alias')
    manifest = attempt.prepare(entries, **request)
    primary['node_targeting']['denied_nodes'].append('compute-a')
    node, = node_targeting.strict_nodes(nodes(), [])
    assert not node_targeting.admission(node, 24, 48, selected)['selectable']
    with pytest.raises(ValueError, match='Target node is not allowed'):
        attempt.prepare(entries, **request)
    with pytest.raises(ValueError, match='Target node is not allowed'):
        submit.preflight(entries, [manifest['attempt_id']])


@pytest.mark.parametrize('cap', [None, 'max_committed_cores', 'max_queued_cores'])
def test_busy_remaining_node_prepares_and_needs_explicit_queue(remaining, monkeypatch, cap):
    cfg, args, fake = remaining
    allocation(fake, 96, 96, owner='fixture', assigned='128gb')
    publish(cfg, fake)
    options = args | {'node_fraction': '1/4'}
    first = attempt.prepare(cfg, **options)
    with pytest.raises(ValueError, match='Only 0 CPU slots remain'):
        submit.submit(cfg, [first['attempt_id']], fake,
                      approval_id=approval.create(cfg, args['study_name'], [first['attempt_id']], 'Synthetic scope')['id'])
    first_path = attempt.find(cfg, first['attempt_id'])
    tampered = deepcopy(first)
    tampered['node_target']['allow_queue'] = True
    with pytest.raises(ValueError, match='Prepared script differs'):
        attempt.verified_files(cfg, first_path, tampered)
    assert not (first_path / '.submit-claim').exists()
    assert state.read(first_path)['state'] == 'prepared'

    second = attempt.prepare(cfg, **options, allow_queue=True, replacement_of=first['attempt_id'])
    path = attempt.find(cfg, second['attempt_id'])
    assert b'allow_queue=true\n' in attempt.verified_files(cfg, path, second)['job.pbs']
    fake.job = Result(stdout=f"Job Id: 123.fixture\n    Job_Name = {second['pbs_job_name']}\n    job_state = Q\n")
    monkeypatch.setattr(confirm, 'confirm', lambda _: True)
    if cap:
        cfg['resources'][cap] = 96 if cap == 'max_committed_cores' else 23
        with pytest.raises(ValueError, match='[Cc]ore limit exceeded'):
            submit.submit(cfg, [path.name], fake)
        assert 'submit' not in fake.operations()
    else:
        submit.submit(cfg, [path.name], fake, wait_reason='Waiting for the previous submission')
        assert fake.operations().count('submit') == 1
        assert state.read(path)['node_placement']['state'] == 'pending'
        reason, = events(path, 'submit_wait')
        assert reason['reason'] == 'Waiting for the previous submission'
        assert reason['prepared_at'] == second['created_at']
        assert datetime.fromisoformat(reason['authorization_verified_at']).tzinfo is not None


def test_empty_only_policy_cannot_be_overridden_by_queue(remaining):
    cfg, args, _ = remaining
    site = cfg['node_targeting']['occupied_policy']
    site['remaining_nodes'].remove('compute-a')
    site['empty_only'].append('compute-a')
    with pytest.raises(ValueError, match='only to an empty node'):
        attempt.prepare(cfg, **args, allow_queue=True)


def test_pbs_unknown_memory_rejection_keeps_node_and_claim(remaining):
    cfg, args, fake = remaining
    allocation(fake, 96, 15)
    publish(cfg, fake)
    manifest = attempt.prepare(cfg, **(args | dict(node_fraction='1/4')))
    path = attempt.find(cfg, manifest['attempt_id'])
    fake.qsub = Result(returncode=1, stderr='qsub: temporarily insufficient memory\n')
    auth = approval.create(cfg, args['study_name'], [path.name], 'Synthetic authorization')
    with pytest.raises(ValueError, match='qsub explicitly rejected'):
        submit.submit(cfg, [path.name], fake, approval_id=auth['id'])
    current = state.read(path)
    assert current['state'] == 'failed_presubmit' and (path / '.submit-claim').is_file()
    assert current['node_rejection'] == dict(node='compute-a', returncode=1,
                                             reason='qsub: temporarily insufficient memory')
    assert events(path, 'submit_rejection') == [current['node_rejection']]
    assert events(path, 'submit_wait')[0]['reason'] == 'unknown'
    assert fake.operations().count('submit') == 1
    with pytest.raises(ValueError, match='already consumed'):
        submit.submit(cfg, [path.name], fake)
    assert attempt.read_manifest(path) == manifest and fake.operations().count('submit') == 1


@pytest.fixture
def slurm_target(multi, tmp_path, monkeypatch):
    args = arguments(multi, tmp_path) | dict(cluster='batch')
    batch = multi['clusters']['batch']
    batch['denied_nodes'] = ['node-denied']
    batch['resources']['max_committed_cores'] = 88
    selected = config.select_cluster(multi, 'batch')
    fake = SlurmFake(selected)
    monkeypatch.setattr(monitor, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    observed = monitor.sample(selected, fake, interval=60)
    assert observed['ok'] and observed['schema'] == 'ag-monitor/1'
    assert observed['interval_seconds'] == 60 and 'node_targeting' not in observed['cluster']
    assert observed['own']['tiers'] == batch['resources']['tiers']
    fake.calls.clear()
    return multi, args, fake


def test_slurm_target_is_byte_bound_and_checked_by_range_approval(slurm_target, monkeypatch, capsys):
    cfg, args, fake = slurm_target
    monkeypatch.setattr(cli, 'load_config', lambda: cfg)
    command = ['prepare', '--study', args['study_name'], '--cluster', 'batch', '--template', 'gaussian',
               '--input', str(args['input_path']), '--walltime', args['walltime'], '--label', args['label'],
               '--method-basis', args['method_basis'], '--cores', '9', '--mem-gb', '33',
               '--target-node', 'node-a', '--json']
    assert cli.main(command) == 0
    manifest = json.loads(capsys.readouterr().out)
    path = attempt.find(cfg, manifest['attempt_id'])
    files = attempt.verified_files(cfg, path, manifest)
    selected = config.select_cluster(cfg, 'batch')
    ordinary = {k: v for k, v in manifest.items() if k != 'node_target'}
    original_selected = deepcopy(selected)
    original_selected['denied_nodes'] = []
    legacy_script = render.render(original_selected, ordinary, 'water.gjf').encode()
    targeted_script = files['job.slurm']
    assert targeted_script.replace(b'#SBATCH --nodelist=node-a\n', b'', 1) == legacy_script
    assert b'#SBATCH --cpus-per-task=9\n#SBATCH --mem=33G\n' in targeted_script
    assert b'PBS_NODEFILE' not in targeted_script and b'#SBATCH --no-requeue\n' in targeted_script
    excluded_script = render.render(selected, ordinary, 'water.gjf').encode()
    assert excluded_script.replace(b'#SBATCH --exclude=node-denied\n', b'', 1) == legacy_script
    assert manifest['node_target'] == {'name': 'node-a'}
    tampered = deepcopy(manifest)
    tampered['node_target']['name'] = 'node-other'
    with pytest.raises(ValueError, match='Prepared script differs'):
        attempt.verified_files(cfg, path, tampered)

    def scope(nodes):
        return approval.create_range(cfg, args['study_name'], 'Synthetic scope', clusters=['batch'],
                                     templates=['gaussian'], max_cores_per_job=9, max_walltime='01:00:00',
                                     max_attempts=1, allowed_nodes={'batch': nodes} if nodes else None)['id']

    for invalid in ([], ['node-other']):
        with pytest.raises(ValueError, match='allowed_nodes'):
            submit.submit(cfg, [path.name], fake, approval_id=scope(invalid))
    assert fake.calls == []
    result, = submit.submit(cfg, [path.name], fake, approval_id=scope(['node-a']))
    assert result['state'] == 'submitted' and 'node_placement' not in result
    assert not set(fake.operations()) & {'nodes', 'jobs', 'pbs_target_probes'}
    dispatched, = [command.text for command in fake.calls if command.operation == 'submit']
    assert 'sbatch --parsable job.slurm' in dispatched


def test_slurm_denials_precede_any_scheduler_calls(slurm_target):
    cfg, args, fake = slurm_target
    for name in ('node-denied', 'node-a,node-b', 'node-[1-4]'):
        with pytest.raises(ValueError, match='Target node is not allowed|Invalid target node'):
            attempt.prepare(cfg, **args, target_node=name)
    manifest = attempt.prepare(cfg, **args, target_node='node-a')
    cfg['clusters']['batch']['denied_nodes'].append('node-a')
    with pytest.raises(ValueError, match='denied_nodes'):
        submit.submit(cfg, [manifest['attempt_id']], fake)
    assert fake.calls == []


def test_slurm_peer_denials_follow_shared_account(slurm_target):
    cfg, args, fake = slurm_target
    manifest = attempt.prepare(cfg, **args, target_node='node-a')
    alias = deepcopy(cfg['clusters']['batch'])
    alias.update(partition='synthetic-partition', denied_nodes=['node-a'])
    cfg['clusters']['alias'] = alias
    with pytest.raises(ValueError, match='denied_nodes'):
        submit.submit(cfg, [manifest['attempt_id']], fake)
    assert fake.calls == []
    ordinary = attempt.prepare(cfg, **args)
    path = attempt.find(cfg, ordinary['attempt_id'])
    files = attempt.verified_files(cfg, path, ordinary)
    assert b'#SBATCH --exclude=node-a,node-denied\n' in files['job.slurm']


def test_cluster_discovery_preserves_tiers_and_pbs_only_ratios(slurm_target):
    cfg, _, _ = slurm_target
    cfg['clusters']['default']['resources']['max_committed_cores'] = 88
    from test_node_targeting import policy
    cfg['clusters']['default']['node_targeting'] = policy()
    rows = {row['name']: row for row in clusters.describe(cfg)['clusters']}
    assert 'node_targeting' not in rows['batch'] and 'denied_nodes' not in rows['batch']
    assert rows['batch']['resources']['tiers'] == cfg['clusters']['batch']['resources']['tiers']
    assert rows['default']['node_targeting'] == {'default_fraction': '1/2', 'fractions': ['1/2', '1/4', '1']}
    assert monitor.watch_seconds('30') == 30 and monitor.watch_seconds('600') == 600
    for interval in ('29', '601'):
        with pytest.raises(ArgumentTypeError):
            monitor.watch_seconds(interval)


@pytest.mark.parametrize('mode', ['configured', 'denied-template', 'missing-program', 'slurm'])
def test_multiwfn_uses_any_eligible_pbs_entry(nci_cfg, tmp_path, mode):
    peer = {k: deepcopy(v) for k, v in nci_cfg.items() if k not in ('local', '_config_dir')}
    selected_cfg = dict(local=nci_cfg['local'], _config_dir=nci_cfg['_config_dir'], clusters={'fixture-pbs': peer})
    if mode == 'slurm':
        peer['scheduler'] = 'slurm'
    elif mode == 'denied-template':
        peer['allowed_templates'] = ['gaussian']
    elif mode == 'missing-program':
        del peer['programs']['multiwfn']
    selected = config.select_cluster(selected_cfg, 'fixture-pbs')
    assert route._enabled(selected, 'multiwfn') is (mode == 'configured')
    if mode == 'configured':
        publish_named_pbs_node(selected)
        path, manifest = prepare_nci(selected_cfg, tmp_path, cluster='fixture-pbs', target_node='compute-a')
        assert manifest['scheduler'] == 'pbs' and manifest['node_target']['name'] == 'compute-a'
        files = attempt.verified_files(selected_cfg, path, manifest)
        assert files['multiwfn-settings.ini'] == b'nthreads= 4\n'
        assert b'#PBS -l nodes=compute-a:ppn=4\n' in files['job.pbs']
        fake = TargetFake(selected)
        approved = approval.create(selected_cfg, 'smoke', [path.name], 'Synthetic named PBS approval')
        result, = submit.submit(selected_cfg, [path.name], fake, approval_id=approved['id'])
        assert result['state'] == 'submitted' and result['job_id'] == 'fixture-pbs:123.fixture'
        assert fake.operations().count('pbs_target_probes') == 2
    else:
        with pytest.raises(ValueError, match='only on PBS|allowed_templates|programs.multiwfn'):
            prepare_nci(selected_cfg, tmp_path, cluster='fixture-pbs')
