"""T277. Isolated HOME, synthetic registries and recording transports only."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
import json
import threading

import pytest

from ag import approval, attempt, autonomy, budget, config, state, status, submission, submit
from ag import autonomy_submission as records
from ag.locks import claim, submission_lock
from ag.transport import Result
from test_autonomy_submission import actual_unknown_resolution, selector
from test_core import Fake, allow, cfg, job_text, prepared
from test_shared_cluster_caps import shared
from test_slurm import multi, prepare, SlurmFake
from test_t216_reservation_audit import forbid_writes_and_locks, snapshot


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    original = config.ssh_identity
    monkeypatch.setattr(config, 'ssh_identity', lambda entry: (entry['ssh']['host'], 22, 'fixture'))
    allow(monkeypatch)
    return original


def dispatch(raw, folder, cluster='default', label='sp', job=None):
    path, m = prepare(raw, folder, cluster, label)
    entry = config.select_cluster(raw, cluster)
    fake = (Fake if cluster == 'default' else SlurmFake)(entry)
    if job:
        fake.qsub = Result(stdout=job + '\n')
    submit.submit(raw, [path.name], fake)
    return entry, path, m


def separate(raw, folder, *, config_dir=True):
    other = deepcopy(raw)
    other['local']['studies_root'] = str(folder / 'other-studies')
    if config_dir:
        other['_config_dir'] = str(folder / 'other-config')
        Path(other['_config_dir']).mkdir()
    return other


@pytest.mark.parametrize('damage', ['directory', 'rollback', 'marker', 'root', 'both'])
def test_no_silent_reinitialization(cfg, tmp_path, damage):
    entry, path, m = dispatch(cfg, tmp_path)
    directory = budget.pending_directory(entry)
    marker = budget._marker_path(directory)
    if damage == 'rollback':
        before = (directory / 'state.json').read_bytes()
        with submission_lock(entry):
            budget.Pending.open(entry).save()
        (directory / 'state.json').write_bytes(before)
    if damage in ('directory', 'both'):
        directory.rename(directory.with_suffix('.preserved'))
    if damage in ('marker', 'both'):
        marker.unlink()
    if damage == 'root':
        Path(cfg['local']['studies_root']).rename(tmp_path / 'preserved')
    before = snapshot(tmp_path)
    with pytest.raises(ValueError) as caught:
        budget.Pending.open(entry, initialize=submit._initialize_pending)
    assert caught.value.diagnostic.issue == budget.Issue.PENDING_CORRUPT
    report = records.audit_reservations(cfg)
    assert not report['ok'] and not report['action_permitted'] and not report['coverage']['complete']
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize('cluster', ['default', 'batch'])
def test_other_config_cannot_overbook_between_upload_and_echo(multi, tmp_path, cluster):
    multi['clusters'][cluster]['resources']['max_committed_cores'] = 8
    other = separate(multi, tmp_path)
    other['clusters'][cluster]['resources']['max_committed_cores'] = 16
    first, m = prepare(multi, tmp_path, cluster)
    second, _ = prepare(other, tmp_path, cluster, 'other')
    entry, peer = (config.select_cluster(raw, cluster) for raw in (multi, other))
    transport = Fake if cluster == 'default' else SlurmFake
    started, finish = threading.Event(), threading.Event()

    class Pause(transport):
        def run(self, command):
            if command.operation == 'submit':
                started.set()
                assert finish.wait(5)
            return super().run(command)

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(submit.submit, multi, [first.name], Pause(entry))
        try:
            assert started.wait(5)
            fake = transport(peer)
            with pytest.raises(ValueError, match='8 occupied.*8 cap'):
                submit.submit(other, [second.name], fake)
            assert 'submit' not in fake.operations() and not (second / '.submit-claim').exists()
        finally:
            finish.set()
        future.result(timeout=5)
    if cluster == 'batch':
        budget.settle(entry, m, '00:00:01', job_id='123')
    state.write(first, 'finished')
    assert submit.submit(other, [second.name], transport(peer))[0]['state'] == 'submitted'


@pytest.mark.parametrize('cluster', ['default', 'batch'])
def test_unmerged_alias_is_an_account_error(multi, tmp_path, monkeypatch, cluster):
    entry = multi['clusters'][cluster]
    peer = multi['clusters']['alias'] = deepcopy(entry)
    peer['ssh']['host'] = 'different'
    monkeypatch.setattr(config, 'ssh_identity', lambda _: ('same', 22, 'fixture'))
    path, _ = prepare(multi, tmp_path, cluster)
    with pytest.raises(ValueError) as refused:
        submit.preflight(multi, [path.name])
    assert refused.value.diagnostic.issue == budget.Issue.ACCOUNT_IDENTITY_UNMERGED


def test_composite_keys_and_witness_home(cfg, tmp_path, monkeypatch):
    entry, path, m = dispatch(cfg, tmp_path)
    other = separate(cfg, tmp_path, config_dir=False)
    peer, second, _ = dispatch(other, tmp_path, job='124.fixture')
    assert path.name == second.name
    index = budget.Pending.inspect(peer)
    assert len(index.entries) == 2 and len(index.coverage) == 2
    assert {row['job_id'] for row in index.entries.values()} == {'123.fixture', '124.fixture'}
    assert submit._pending_usage(entry, [], 'fixture', preview=True) == 16
    home = tmp_path / 'empty-home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    assert budget.Pending.inspect(config.select_cluster(separate(cfg, tmp_path))).configs == {}
    assert not list(home.iterdir())


def test_collision_in_one_legacy_ledger_is_not_resolved_by_composite_key(multi, tmp_path):
    entry, path, m = dispatch(multi, tmp_path, 'batch')
    raw = separate(multi, tmp_path, config_dir=False)
    other, _ = prepare(raw, tmp_path)
    assert other.name == path.name
    claim(other / '.submit-claim')
    state.write(other, 'submitting')
    before = budget.ledger_path(entry).read_bytes()
    with pytest.raises(ValueError) as error:
        budget.Pending.open(config.select_cluster(raw, 'batch'), initialize=submit._initialize_pending)
    assert error.value.diagnostic.issue == budget.Issue.LEDGER_UNVERIFIED
    assert budget.ledger_path(entry).read_bytes() == before


def test_v1_only_upgrades_on_write(cfg, tmp_path, monkeypatch):
    path, m = prepare(cfg, tmp_path, 'default')
    entry = config.select_cluster(cfg)
    claim(path / '.submit-claim')
    state.write(path, 'submitting')
    state.write(path, 'unknown')
    directory = budget.pending_directory(entry)
    directory.mkdir()
    root = approval.digest(str(Path(cfg['local']['studies_root']).absolute()))
    row = dict(root=root, cluster='default', study_id='water', cores=8,
               bundle_sha256=m['bundle_sha256'], timestamp=m['created_at'], job_id=None, state='unknown')
    data = dict(schema='ag-pending/1', account=directory.name, coverage={root: ['default']},
                ledgers=[], attempts={path.name: row})
    file = directory / 'state.json'
    file.write_bytes(budget.disk.encode(dict(data, sha256=approval.digest(data))))
    before = snapshot(tmp_path), snapshot(Path.home())
    with monkeypatch.context() as readonly:
        forbid_writes_and_locks(readonly)
        assert submit._pending_usage(entry, [], 'fixture', preview=True) == 8
        assert records.audit_reservations(cfg)['ok']
        assert (snapshot(tmp_path), snapshot(Path.home())) == before
    valid = file.read_bytes()
    file.write_bytes(valid.replace(b'"cores":8', b'"cores":9'))
    with pytest.raises(ValueError):
        budget.Pending.inspect(entry)
    file.write_bytes(valid)
    with submission_lock(entry):
        budget.Pending.open(entry, initialize=submit._initialize_pending)
    assert json.loads(file.read_bytes())['schema'] == 'ag-pending/2'
    assert budget.Pending.inspect(entry).generation == 1


def test_prune_requires_verified_drain_and_retains_ledger(shared, tmp_path):
    selected, path, m = dispatch(shared, tmp_path, 'batch')
    peer = config.select_cluster(shared, 'trial')
    with pytest.raises(ValueError):
        budget.prune_pending_entry(peer, 'batch')
    budget.settle(selected, m, '00:00:02', job_id='batch:123')
    state.write(path, 'finished')
    before = budget.ledger_path(selected).read_bytes()
    budget.prune_pending_entry(peer, 'batch')
    del shared['clusters']['batch']
    shared['clusters']['renamed'] = deepcopy(shared['clusters']['trial'])
    shared['clusters']['renamed']['resources']['max_committed_cores'] = 16
    with submission_lock(peer):
        index = budget.Pending.open(peer, initialize=submit._initialize_pending)
    assert index.limits()[0] == 16 and 'batch' in index.retired
    assert 'batch' not in index.ledgers and budget.ledger_path(selected).read_bytes() == before


@pytest.mark.parametrize('damage', ['claim', 'missing_pending', 'ledger', 'manifest', 'echo'])
def test_audit_checks_both_directions_without_locks(multi, tmp_path, monkeypatch, damage):
    entry, path, m = dispatch(multi, tmp_path, 'batch')
    if damage == 'claim':
        (path / '.submit-claim').write_text('corrupt')
    elif damage == 'missing_pending':
        with submission_lock(entry):
            index = budget.Pending.open(entry)
            index.entries.clear()
            index.save()
    elif damage == 'ledger':
        budget.ledger_path(entry).unlink()
    elif damage == 'manifest':
        (path / 'manifest.json').write_text('{}')
    else:
        with submission_lock(entry):
            assert submit._pending_usage(entry, [dict(job_id='123', name=path.name, cores=8)], 'fixture') == 0
    before = snapshot(tmp_path), snapshot(Path.home())
    forbid_writes_and_locks(monkeypatch)
    monkeypatch.setattr(budget.Pending, 'open', lambda *a, **k: pytest.fail('write decoder'))
    for scope in (None, 'batch'):
        report = records.audit_reservations(multi, pbs_cluster=scope)
        assert report['ok'] == report['coverage']['complete'] == (damage == 'echo'), report['coverage']
        assert not report['action_permitted']
        assert any(r['source'].startswith('pending_') and r['classification'] ==
                   ('echoed' if damage == 'echo' else 'refused') for r in report['records'])
    assert (snapshot(tmp_path), snapshot(Path.home())) == before


@pytest.mark.parametrize('kind', ['settled', 'late', 'rejected', 'job_id', 'bundle_sha256', 'ambiguous'])
def test_ledger_first_crash_and_retry(multi, tmp_path, monkeypatch, kind):
    entry = config.select_cluster(multi, 'batch')
    path, m = prepare(multi, tmp_path)
    rejected = kind in ('rejected', 'ambiguous')
    fake = SlurmFake(entry)
    if rejected:
        with submission_lock(entry):
            budget.Pending.open(entry, initialize=submit._initialize_pending)
            authorization = approval.authorize(entry, [(path, m, attempt.verified_files(entry, path, m))])
            claim(path / '.submit-claim')
            budget.reserve(entry, m, dict(cluster='batch', attempts={}))
            state.write(path, 'submitting')
            approval.archive(path, authorization, 'Synthetic authorized submission')
            submit._dispatch_hold(entry, m, 'fixture', [])
            state.write(path, 'failed_presubmit' if kind == 'rejected' else 'unknown')
    elif kind == 'late':
        fake.qsub = Result(255)
        with pytest.raises(submit.UnknownSubmission):
            submit.submit(multi, [path.name], fake)
        submission.record(path, m, '123')
    else:
        submit.submit(multi, [path.name], fake)
    options = dict(rejected=True) if rejected else dict(elapsed='00:00:02', job_id='batch:123')
    if kind == 'ambiguous':
        before = budget.ledger_path(entry).read_bytes()
        with pytest.raises(ValueError, match='positive presubmit'):
            budget.settle(entry, m, **options)
        assert budget.ledger_path(entry).read_bytes() == before
        # Simulate an old unproven rejection without an authorized receipt.
        ledger = json.loads(before)
        ledger['attempts'][path.name].update(state='rejected', job_id=None, reserved=0)
        budget.write(entry, ledger)
    else:
        with monkeypatch.context() as crash:
            crash.setattr(budget.Pending, 'save', lambda self: (_ for _ in ()).throw(RuntimeError('power loss')))
            with pytest.raises(RuntimeError, match='power loss'):
                budget.settle(entry, m, **options)
    file = budget.ledger_path(entry)
    if kind in ('job_id', 'bundle_sha256'):
        ledger = json.loads(file.read_bytes())
        ledger['attempts'][path.name][kind] = 'batch:456' if kind == 'job_id' else 'f' * 64
        file.write_text(json.dumps(ledger))
    before = snapshot(tmp_path), snapshot(Path.home())
    original = file.read_bytes()
    invalid = kind in ('job_id', 'bundle_sha256', 'ambiguous')
    with monkeypatch.context() as readonly:
        forbid_writes_and_locks(readonly)
        if invalid:
            with pytest.raises(ValueError):
                submit._pending_usage(entry, [], None, preview=True)
        else:
            assert submit._pending_usage(entry, [], None, preview=True) == 0
        report = records.audit_reservations(multi, pbs_cluster='batch')
        assert report['ok'] is not invalid, report['coverage']
        assert (snapshot(tmp_path), snapshot(Path.home())) == before
    with submission_lock(entry):
        if invalid:
            with pytest.raises(ValueError):
                submit._pending_usage(entry, [], None)
            assert budget.Pending.inspect(entry).entries
        else:
            assert submit._pending_usage(entry, [], None) == 0
            assert not budget.Pending.inspect(entry).entries
    if not invalid:
        budget.settle(entry, m, **options)
    assert file.read_bytes() == original


@pytest.mark.parametrize('actual_unknown_resolution', ['pbs', 'slurm'], indirect=True)
def test_unknown_release_never_deletes_hold(actual_unknown_resolution):
    cfg, path, m, saved, clock, negative = actual_unknown_resolution
    entry = config.select_cluster(cfg)
    slurm = m['scheduler'] == 'slurm'
    if slurm:
        budget.reserve(entry, m, dict(cluster='default', attempts={}))
    autonomy.resolve_attempt(cfg, 'smoke', path.name, 'Synthetic human resolution')
    name = path.name if slurm else m['pbs_job_name']
    with submit.autonomous_transaction(entry):
        budget.Pending.open(entry, initialize=submit._initialize_pending)
        before = snapshot(budget.pending_directory(entry))
        assert submit._pending_usage(entry, [], 'fixture') == 0
        for visible in (name, name[:-2] + '+'):
            job = (dict(job_id='912', name=visible) if slurm else
                   dict(job_id='912.fixture', Job_Name=visible, Job_Owner='fixture@host'))
            assert submit._pending_usage(entry, [job], 'fixture') == 8
        clock[0] += 601
        assert submit._pending_usage(entry, [], 'fixture') == 8
        assert snapshot(budget.pending_directory(entry)) == before


def test_interrupted_three_way(cfg, tmp_path):
    entry, path, m = dispatch(cfg, tmp_path)
    state.write(path, 'interrupted')
    active = status.parse_jobs(job_text(m))
    retained = status.parse_jobs(job_text(m, state_='C'))
    with submission_lock(entry):
        assert submit._pending_usage(entry, [], 'fixture') == 8
        assert submit._pending_usage(entry, active, 'fixture') == 0
        assert submit._pending_usage(entry, retained, 'fixture') == 8
        with pytest.raises(ValueError, match='identity mismatch'):
            submit._pending_usage(entry, status.parse_jobs(job_text(m, cores=1)), 'fixture')
    for read in (records.read_pbs_reservations, records.read_reservations):
        row, = read(cfg)['placements']
        assert row['job_id'] == '123.fixture' and row['state'] != 'finished'
    report = records.audit_reservations(cfg, pbs_cluster='default')
    assert report['ok'] and not report['action_permitted']
    assert report['pbs']['local_placements'][0]['cores'] == 8
    state.write(path, 'running')
    assert submit._pending_usage(entry, [], 'fixture', preview=True) == 8


def test_distinct_accounts_do_not_import_each_others_holds(cfg, tmp_path):
    cfg['resources']['max_committed_cores'] = 8
    dispatch(cfg, tmp_path)
    other = separate(cfg, tmp_path)
    other['ssh']['host'] = 'independent'
    entry, _, _ = dispatch(other, tmp_path)
    assert len(budget.Pending.inspect(entry).entries) == 1


def test_witness_compares_the_final_snapshot_before_dispatch(cfg, tmp_path):
    other = separate(cfg, tmp_path)
    first, m = prepare(cfg, tmp_path, 'default')
    entry = config.select_cluster(cfg)
    with submission_lock(entry):
        before = budget.Pending.open(entry, initialize=submit._initialize_pending)
        with ThreadPoolExecutor(1) as pool:
            pool.submit(dispatch, other, tmp_path, label='peer').result(timeout=5)
        before.add(m)
        with pytest.raises(ValueError):
            before.save(dispatch=True)
        assert not budget.Pending.inspect(entry).entries


@pytest.mark.parametrize('legacy', [True, False])
def test_interrupted_bound_legacy_vs_dispatching(cfg, tmp_path, legacy):
    path, m = prepare(cfg, tmp_path, 'default')
    entry = config.select_cluster(cfg)
    with submission_lock(entry):
        pending = budget.Pending.open(entry, initialize=submit._initialize_pending)
        claim(path / '.submit-claim')
        state.write(path, 'submitting')
        if not legacy:
            approval.archive(path, approval.authorize(entry, []), 'Synthetic pending job')
            pending.add(m)
            pending.save()
        submission.record(path, m, '123.fixture')
        state.write(path, 'submitted', job_id='default:123.fixture')
        state.write(path, 'interrupted')
        assert submit._pending_usage(entry, [], 'fixture', preview=True) == (0 if legacy else 8)
    for read in (records.read_pbs_reservations, records.read_reservations):
        assert len(read(cfg)['placements']) == (0 if legacy else 1)
    assert records.audit_reservations(cfg)['ok']


def test_legacy_reserved_is_reported_without_enabling_or_freeing(multi, tmp_path, monkeypatch):
    path, m = prepare(multi, tmp_path)
    entry = config.select_cluster(multi, 'batch')
    claim(path / '.submit-claim')
    budget.reserve(entry, m, dict(cluster='batch', attempts={}))
    state.write(path, 'submitting')
    state.write(path, 'unknown')
    before = snapshot(tmp_path), snapshot(Path.home())
    forbid_writes_and_locks(monkeypatch)
    report = records.audit_reservations(multi, pbs_cluster='batch')
    assert report['ok'] and not report['action_permitted']
    assert any(row['classification'] == 'legacy_reserved' for row in report['records'])
    assert submit._pending_usage(entry, [], 'fixture', preview=True) == 8
    assert (snapshot(tmp_path), snapshot(Path.home())) == before


def test_current_snapshot_cannot_repair_lost_marker_or_replaced_state(cfg, tmp_path):
    entry, _, _ = dispatch(cfg, tmp_path)
    with submission_lock(entry):
        index = budget.Pending.open(entry)
        directory = budget.pending_directory(entry)
        marker = budget._marker_path(directory)
        raw = marker.read_bytes()
        marker.unlink()
        with pytest.raises(ValueError):
            index.save()
        assert not marker.exists()
        marker.write_bytes(raw)
        (directory / 'state.json').write_bytes(b'{}')
        with pytest.raises(ValueError):
            index.save()
        assert (directory / 'state.json').read_bytes() == b'{}'


def test_pending_expansion_is_scoped_to_witness_even_on_failure(cfg, offline, monkeypatch):
    import subprocess
    selected = config.select_cluster(cfg)
    monkeypatch.setattr(config, 'ssh_identity', offline)
    observations = []
    def expand(argv, **kwargs):
        assert argv[:3] == ['ssh', '-G', '-F'] and kwargs['timeout'] == 15
        observations.append(argv[-1])
        return Result(stdout='hostname synthetic\nport 22\nuser fixture\n')

    def timeout(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs['timeout'])

    monkeypatch.setattr(subprocess, 'run', timeout)
    monkeypatch.setattr(config, '_pending_run', expand)
    assert config.pending_account(selected) == config.expanded_account(selected, ('synthetic', 22, 'fixture'))
    assert config.ssh_identity(selected) is None
    monkeypatch.setattr(subprocess, 'run', expand)
    monkeypatch.setattr(config, '_pending_run', timeout)
    with pytest.raises(ValueError, match='Cannot verify local'):
        config.pending_account(selected)
    assert config.ssh_identity(selected) == ('synthetic', 22, 'fixture')
    assert observations == [selected['ssh']['host']] * 2


@pytest.mark.parametrize('scheduler', ['pbs', 'slurm'])
@pytest.mark.parametrize('registered', [True, False])
def test_history_is_witnessed_by_root_and_entry(multi, tmp_path, scheduler, registered):
    # Both accounts use "default". Only the first owns that name in the
    # historical root. The other login also has two independent entries there.
    other = separate(multi, tmp_path)
    template = deepcopy(multi['clusters']['default' if scheduler == 'pbs' else 'batch'])
    template['ssh']['host'] = 'independent'
    other['clusters'] = {name: deepcopy(template) for name in ('default', 'second', 'third')}
    history = dict(other, local=multi['local'])
    expected = {}
    for name in ('second', 'third'):
        path, m = prepare(history, tmp_path, name, 'legacy-' + name)
        claim(path / '.submit-claim')
        if scheduler == 'slurm':
            budget.reserve(config.select_cluster(history, name), m, dict(cluster=name, attempts={}))
        state.write(path, 'submitting')
        state.write(path, 'unknown')
        expected[name] = path.name
    if registered:
        first, _, _ = dispatch(multi, tmp_path)
    else:
        first = config.select_cluster(multi)
        with submission_lock(first):
            budget.Pending.open(first, initialize=submit._initialize_pending)
    original = budget.Pending.inspect(first)
    root = original.root
    assert original.coverage == {root: ['default']}
    assert (root in budget._registered_roots(config.select_cluster(other))) == registered
    prepare(other, tmp_path, 'default', 'local')
    selected = config.select_cluster(other, 'second')
    before = snapshot(tmp_path), snapshot(Path.home())
    assert submit._pending_usage(selected, [], 'fixture', preview=True) == 16
    assert (snapshot(tmp_path), snapshot(Path.home())) == before
    with submission_lock(selected):
        pending = budget.Pending.open(selected, initialize=submit._initialize_pending)
        assert pending.coverage == {root: ['second', 'third'], pending.root: ['default', 'second', 'third']}
        assert {key: row['state'] for key, row in pending.entries.items()} == {
            budget.pending_key(root, 'water', aid): 'unknown' for aid in expected.values()}
        if scheduler == 'slurm':
            assert pending.ledgers == set(expected)
        # A subsequent extend must neither backfill the foreign default nor
        # re-import our existing entries. Reverse audit has the same scope.
        assert not pending.extend(lambda *a, **kw: pytest.fail('Unexpected history rescan'))
        budget.audit_pending(pending, None, names=config.shared_clusters(selected))
        other['clusters']['fourth'] = deepcopy(template)
        expanded = config.select_cluster(other, 'second')
        updated = budget.Pending.open(expanded, initialize=submit._initialize_pending)
        assert updated.coverage[root] == ['fourth', 'second', 'third']
        assert updated.entries == pending.entries
        assert submit._pending_usage(expanded, [], 'fixture') == 16
    assert budget.Pending.inspect(first).payload() == original.payload()


def test_new_peer_discovers_previously_excluded_root(multi, tmp_path):
    first, _, _ = dispatch(multi, tmp_path)
    root = budget.Pending.inspect(first).root
    other = separate(multi, tmp_path)
    other['clusters']['default']['ssh']['host'] = 'independent'
    prepare(other, tmp_path, 'default', 'local')
    selected = config.select_cluster(other)
    with submission_lock(selected):
        pending = budget.Pending.open(selected, initialize=submit._initialize_pending)
        assert root not in pending.coverage
    other['clusters']['second'] = deepcopy(other['clusters']['default'])
    path, m = prepare(dict(other, local=multi['local']), tmp_path, 'second', 'legacy')
    claim(path / '.submit-claim')
    state.write(path, 'submitting')
    state.write(path, 'unknown')
    selected = config.select_cluster(other)
    with submission_lock(selected):
        pending = budget.Pending.open(selected, initialize=submit._initialize_pending)
        assert pending.coverage[root] == ['second']
        assert set(pending.entries) == {pending.key(m, root)}
        assert submit._pending_usage(selected, [], 'fixture') == 8


@pytest.mark.parametrize('aborted', [True, False])
def test_enabled_pbs_audits_autonomous_presubmit_ownership(cfg, prepared, selector, monkeypatch, aborted):
    from test_autonomy import VERSIONS, spec
    from test_autonomy_submission import reservation_context, selection_for

    path, _ = prepared
    selected = config.select_cluster(cfg)
    with submission_lock(selected):
        pending = budget.Pending.open(selected, initialize=submit._initialize_pending)
    assert pending.generation and not pending.entries
    monkeypatch.setattr(autonomy, 'now', lambda: 1000.0)
    monkeypatch.setattr(autonomy, 'versions', lambda: deepcopy(VERSIONS))
    autonomy.initialize(cfg, 'smoke')
    plan = autonomy.create_plan(cfg, 'smoke', spec())
    autonomy.confirm(cfg, 'smoke', plan['plan_id'], plan['sha256'], 'Synthetic confirmed plan')
    begun = autonomy.begin(cfg, 'smoke', plan['plan_id'], 'Synthetic confirmed round')
    run = autonomy.start(cfg, 'smoke', plan['plan_id'], 'fixture-owner')
    owner = dict(round_id=begun['state']['current_round'], run_id=run['run_id'])
    context = reservation_context(cfg, path, selector[0], **owner, plan_sha256=plan['sha256'],
                                  selection=selection_for(cfg, path, selector[0], **owner))
    with records.machine_lock(), autonomy.submission_guard(
            cfg, 'smoke', run['run_id'], run['token'], plan_sha256=plan['sha256']) as guard:
        saved = records.write_reservation(cfg, path, context, verified_state=guard.snapshot)
        claim(path / '.submit-claim')
        approval.archive(path, saved['authorization'], saved['record']['summary'])
        guard.consume(saved['consume'])
        if aborted:
            guard.abort_before_dispatch(path.name, 'Synthetic upload failure')
    state.write(path, 'submitting')
    state.write(path, 'failed_presubmit')
    before = snapshot(path.parent.parent), snapshot(Path.home()), snapshot(Path(cfg['_config_dir']))
    forbid_writes_and_locks(monkeypatch)
    for scope in (None, 'default'):
        report = records.audit_reservations(cfg, pbs_cluster=scope)
        assert not report['action_permitted']
        row, = [r for r in report['records'] if r['source'] == 'pending_claim' and r['attempt_id'] == path.name]
        assert row['classification'] == ('never_dispatched' if aborted else 'refused'), row
        assert report['ok'] == report['coverage']['complete'] == aborted, report['coverage']
        if not aborted:
            assert 'Terminal ownership mismatch' in row['reasons']
            if scope:
                assert report['pbs']['local_placements'] is None
    assert (snapshot(path.parent.parent), snapshot(Path.home()), snapshot(Path(cfg['_config_dir']))) == before


def test_prune_keeps_historical_root_when_its_only_owned_entry_drains(multi, tmp_path):
    prepare(multi, tmp_path, 'default')
    first = config.select_cluster(multi)
    with submission_lock(first):
        root = budget.Pending.open(first, initialize=submit._initialize_pending).root
    other = separate(multi, tmp_path)
    other['clusters']['default']['ssh']['host'] = 'independent'
    other['clusters']['second'] = deepcopy(other['clusters']['default'])
    prepare(other, tmp_path, 'default')
    selected = config.select_cluster(other)
    with submission_lock(selected):
        assert budget.Pending.open(selected, initialize=submit._initialize_pending).coverage[root] == ['second']
    budget.prune_pending_entry(selected, 'second')
    del other['clusters']['second']
    selected = config.select_cluster(other)
    with submission_lock(selected):
        index = budget.Pending.open(selected, initialize=submit._initialize_pending)
    assert index.coverage[root] == [] and root in index.retired['second']['coverage']
    assert index.coverage[index.root] == ['default']
