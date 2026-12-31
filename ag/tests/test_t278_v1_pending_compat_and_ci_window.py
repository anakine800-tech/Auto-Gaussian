"""T278 migration uses synthetic v1 bytes and isolated local evidence only."""
import json
from pathlib import Path

import pytest

from ag import approval, autonomy_submission as records, budget, config, state, submission, submit
from ag.locks import claim, submission_lock
from test_autonomy_submission import install_owned, selector
from test_core import cfg, prepared
from test_slurm import multi, prepare
from test_t216_reservation_audit import forbid_writes_and_locks, snapshot
from test_t277_pending_hardening_and_consistency import dispatch, offline


def v1(raw, folder, cluster, status, *, summary=True):
    path, m = prepare(raw, folder, cluster)
    entry = config.select_cluster(raw, cluster)
    slurm = cluster == 'batch'
    claim(path / '.submit-claim')
    if slurm:
        budget.reserve(entry, m, dict(cluster=cluster, attempts={}))
    if status != 'prepared':
        state.write(path, 'submitting')
        if summary:
            approval.archive(path, approval.authorize(entry, []), 'Synthetic submission')
        if status == 'unknown':
            state.write(path, status)
        elif status != 'submitting':
            job = '123' if slurm else '123.fixture'
            submission.record(path, m, job)
            state.write(path, 'submitted', job_id=submission.qualified(m, job))
            if status != 'submitted':
                state.write(path, status)
    directory = budget.pending_directory(entry)
    directory.mkdir()
    root = approval.digest(str(Path(raw['local']['studies_root']).absolute()))
    data = dict(schema='ag-pending/1', account=directory.name, coverage={root: [cluster]},
                ledgers=[cluster] if slurm else [], attempts={})
    (directory / 'state.json').write_bytes(budget.disk.encode(dict(data, sha256=approval.digest(data))))
    return entry, path, m


def check_audit(raw, path, classification):
    report = records.audit_reservations(raw)
    ok = classification != 'refused'
    assert report['action_permitted'] is False
    assert report['ok'] is report['coverage']['complete'] is ok, report['coverage']
    assert any(row['source'] in ('pending_claim', 'pending_binding') and row['attempt_id'] == path.name
               and row['classification'] == classification for row in report['records']), report['coverage']


@pytest.mark.parametrize('cluster,status', [
    ('default', 'submitted'), ('default', 'running'), ('default', 'stalled'),
    ('default', 'awaiting_second_observation'), ('default', 'interrupted'), ('batch', 'running'),
])
def test_v1_audit_preview_and_locked_upgrade(multi, tmp_path, monkeypatch, cluster, status):
    entry, path, m = v1(multi, tmp_path, cluster, status)
    held = status == 'interrupted'
    before = snapshot(tmp_path), snapshot(Path.home())
    with monkeypatch.context() as readonly:
        forbid_writes_and_locks(readonly)
        check_audit(multi, path, 'legacy_v1_interrupted' if held else 'legacy_v1_echoed')
        original = budget.Pending.inspect(entry)
        assert original.legacy_v1 and not original.entries and not original.echoed
        preview = budget.Pending.open(entry, initialize=submit._initialize_pending, preview=True)
        assert preview.legacy_v1 and preview.generation == 0
        assert (snapshot(tmp_path), snapshot(Path.home())) == before
    with submission_lock(entry):
        upgraded = budget.Pending.open(entry, initialize=submit._initialize_pending)
    assert not upgraded.legacy_v1 and upgraded.generation == 1
    file = budget.pending_directory(entry) / 'state.json'
    assert json.loads(file.read_bytes())['schema'] == 'ag-pending/2'
    saved = budget.Pending.inspect(entry)
    assert not saved.legacy_v1 and saved.generation == 1
    for index in (preview, saved):
        assert not (index.echoed if held else index.entries)
        row = (index.entries if held else index.echoed)[index.key(m)]
        approval.timestamp(row['timestamp'])
        assert row == dict(cluster=cluster, root=index.root, study_id=m['study_id'], cores=m['cores'],
                           bundle_sha256=m['bundle_sha256'], job_id='123' if cluster == 'batch' else '123.fixture',
                           state='submitted', timestamp=row['timestamp'])
    check_audit(multi, path, 'pending' if held else 'echoed')
    if held:
        assert submit._pending_usage(entry, [], 'fixture', preview=True) == m['cores']


def test_pre_summary_closed_interruption_is_not_backfilled(multi, tmp_path):
    entry, path, _ = v1(multi, tmp_path, 'default', 'interrupted', summary=False)
    check_audit(multi, path, 'legacy_closed')
    with submission_lock(entry):
        upgraded = budget.Pending.open(entry, initialize=submit._initialize_pending)
    assert not upgraded.entries and not upgraded.echoed


def test_direct_save_cannot_skip_v1_reverse_scan(multi, tmp_path):
    entry, path, m = v1(multi, tmp_path, 'batch', 'running')
    with submission_lock(entry):
        index = budget.Pending.inspect(entry)
        index.save()
        assert index.key(m) in index.echoed and not index.legacy_v1
    check_audit(multi, path, 'echoed')


def refused_upgrade(raw, entry, path):
    directory = budget.pending_directory(entry)
    before = snapshot(directory)
    check_audit(raw, path, 'refused')
    with submission_lock(entry):
        with pytest.raises(ValueError):
            budget.Pending.open(entry, initialize=submit._initialize_pending)
    assert snapshot(directory) == before and not budget._marker_path(directory).exists()


@pytest.mark.parametrize('cluster', ['default', 'batch'])
@pytest.mark.parametrize('status', ['unknown', 'prepared', 'submitting'])
def test_v1_missing_unbound_claim_refused(multi, tmp_path, cluster, status):
    entry, path, _ = v1(multi, tmp_path, cluster, status)
    refused_upgrade(multi, entry, path)


@pytest.mark.parametrize('damage', [
    'bundle', 'claim', 'binding', 'missing_status_job', 'ledger', 'ledger_job', 'bound_unknown',
])
def test_v1_rejects_unverified_echo(multi, tmp_path, damage):
    cluster = 'batch' if damage in ('ledger', 'ledger_job', 'bound_unknown') else 'default'
    entry, path, _ = v1(multi, tmp_path, cluster, 'running')
    if damage == 'bundle':
        next((path / 'inputs').iterdir()).write_bytes(b'changed')
    elif damage == 'claim':
        (path / '.submit-claim').write_bytes(b'invalid')
    elif damage == 'binding':
        state.write(path, 'running', job_id='default:999.fixture')
    elif damage == 'missing_status_job':
        status = path / 'status.json'
        status.write_text(json.dumps(dict(json.loads(status.read_bytes()), job_id=None)))
    elif damage == 'bound_unknown':
        state.write(path, 'unknown')
    else:
        ledger = budget.ledger_path(entry)
        data = json.loads(ledger.read_bytes())
        data['attempts'][path.name].update(dict(reserved=1) if damage == 'ledger' else dict(job_id='999'))
        ledger.write_text(json.dumps(data))
    refused_upgrade(multi, entry, path)


@pytest.mark.parametrize('cluster', ['default', 'batch'])
def test_v2_missing_bound_claim_stays_missing_and_refused(multi, tmp_path, cluster):
    entry, path, _ = dispatch(multi, tmp_path, cluster)
    state.write(path, 'running')
    with submission_lock(entry):
        index = budget.Pending.open(entry)
        index.entries.clear()
        index.save()
        reopened = budget.Pending.open(entry, initialize=submit._initialize_pending)
        assert not reopened.legacy_v1 and not reopened.entries and not reopened.echoed
    check_audit(multi, path, 'refused')


@pytest.mark.parametrize('evidence', ['legacy', 'binding', 'invalid_summary', 'autonomous', 'owner_no_summary'])
def test_enabled_pbs_presubmit_requires_positive_evidence(cfg, prepared, selector, monkeypatch, evidence):
    path, m = prepared
    entry = config.select_cluster(cfg)
    with submission_lock(entry):
        budget.Pending.open(entry, initialize=submit._initialize_pending)
    if evidence in ('autonomous', 'owner_no_summary'):
        _, current = install_owned(cfg, path, selector[0])
        assert current['submissions'][path.name]['aborted_before_dispatch'] is None
        monkeypatch.setattr(records, '_load_state', lambda *args, **kwargs: current)
        if evidence == 'owner_no_summary':
            (path / 'submission-summary.json').unlink()
    else:
        claim(path / '.submit-claim')
        if evidence == 'binding':
            submission.record(path, m, '123.fixture')
        elif evidence == 'invalid_summary':
            (path / 'submission-summary.json').write_text('{}')
    state.write(path, 'submitting')
    state.write(path, 'failed_presubmit')
    forbid_writes_and_locks(monkeypatch)
    check_audit(cfg, path, 'never_dispatched' if evidence == 'legacy' else 'refused')
