"""Synthetic deployment copies are never an independent historical witness."""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from ag import _autonomy_store as disk, _pbs_legacy_directories as legacy, _pbs_legacy_events as events
from ag import _study_directory, autonomy_submission as records, config, pbs_archive_review as inspect
from ag import pbs_history_review as history, pbs_retirement as retire, state, status, submit, transport
from test_core import allow, cfg  # noqa: F401
from test_pbs_retirement import EMPTY, historical  # noqa: F401
from test_slurm import multi, prepare, SlurmFake  # noqa: F401
from test_t216_reservation_audit import forbid_writes_and_locks, snapshot
from test_t263_pbs_history_review import (_finish, _sibling_entries, expired, older_sibling,
                                          separate_synthetic_writes)  # noqa: F401


def _deployment(path, cfg, *, omit=None):
    base = history._base()
    backup = path / 'backup'
    backup.mkdir(parents=True)
    index = base / inspect.INDEX
    shutil.copyfile(index, backup / ('ledger-' + index.name))
    for folder in ('manual-writers', 'autonomy-studies', 'autonomy-reservations'):
        if (base / folder).exists():
            shutil.copytree(base / folder, backup / ('ledger-' + folder),
                            ignore=shutil.ignore_patterns(omit) if omit else None)
    for ledger in Path(cfg['_config_dir']).glob('budget-*.json'):
        shutil.copyfile(ledger, backup / ('ledger-' + ledger.name))
    cutover = path / 'cutover-1'
    cutover.mkdir()
    manifest = {str(p.relative_to(backup)): sha256(p.read_bytes()).hexdigest()
                for p in backup.rglob('*') if p.is_file()}
    for target in [path / 'before.json', *(cutover / (name + '.json')
                                            for name in ('before', 'preserved', 'completed'))]:
        target.write_bytes(disk.encode(manifest))
    (cutover / 'entry-audit.json').write_bytes(disk.encode(dict(ok=True, failures=0)))
    return path


@pytest.fixture
def mixed(multi, tmp_path, monkeypatch, request):
    # The actual writer and transport callback publish an error on *all*
    # targets. Only the first dispatch succeeds. No real transport is used.
    class Batch(SlurmFake):
        record_to = transport.SSHTransport.record_to

        def run(self, command):
            if command.operation == 'create_attempt' and 'submit' in self.operations():
                transport.SSHTransport._record_failure(self, 'synthetic-private-error')
                raise transport.TransportError('fixture')
            return super().run(command)

    allow(monkeypatch)
    monkeypatch.setattr(config, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    folders = [prepare(multi, tmp_path, label='part-' + str(i))[0] for i in range(4)]
    fake = Batch(config.select_cluster(multi, 'batch'))
    fake.qsub = transport.Result(stdout='123\n')
    with pytest.raises(transport.TransportError, match='fixture'):
        submit.submit(multi, [p.name for p in folders], fake)
    fake.accounting = transport.Result(stdout=f'123|{folders[0].name}|fixture|CANCELLED|1:9|00:01:00|8\n')
    status.check(multi, folders[0], fake)
    assert [state.read(p)['state'] for p in folders] == ['finished', 'failed_presubmit', 'prepared', 'prepared']
    root, key, bucket, account, anchor = request.getfixturevalue('historical')
    _finish(next(root.glob('attempts/*/status.json')).parent, '123.fixture')
    index = history._base() / inspect.INDEX
    value = disk.decode(index.read_bytes())
    for i, source in enumerate(_sibling_entries(folders[0], 'unused', monkeypatch), 300):
        if source.exists():
            value['events'][history._key(source)] = [i]
    index.write_bytes(disk.encode(value))
    archive = _deployment(tmp_path / 'archive', multi)
    proposal = retire.review(multi, key, EMPTY)
    retire.review(multi, key, EMPTY, seal=proposal['proposal_sha256'], quote='Synthetic retirement')
    monkeypatch.setattr(events, 'event_store_uuid', lambda dev: 'a' * 32)
    monkeypatch.setattr(history, '_birth_ns', lambda fd: os.fstat(fd).st_ctime_ns)
    monkeypatch.setattr(legacy._DarwinEvents, 'get_id', lambda *args: 5)

    def empty(self, scope, dev, lo, hi, files, *, targets):
        assert (lo, hi, targets) == (0, 5, ())  # no old numbers in the new store
        return []

    monkeypatch.setattr(legacy._DarwinEvents, 'read_ids', empty)
    return key, archive, folders


def _codes(result):
    assert result['ok'] is result['scheduler_queried'] is result['action_permitted'] is False
    assert result['read_only'] and not result['recovery_complete']
    assert result['reserved_cores'] is result['queued_cores'] is result['committed_cores'] is None
    assert all(item['needed'] for item in result['findings'])
    return {item['code'] for item in result['findings']}


def test_all_stages_together_without_writes_or_remote_queries(multi, mixed, monkeypatch, tmp_path, capsys):
    key, archive, folders = mixed
    before = snapshot(Path.home()), snapshot(tmp_path)
    forbid_writes_and_locks(monkeypatch)

    def forbidden(*args, **kwargs):
        pytest.fail('Unexpected publication or transport')

    for obj, name in [(subprocess, 'run'), (_study_directory, 'bind_new'), (retire, 'SSHTransport'),
                      (records, '_read_pbs_account'), (history, 'review')]:
        monkeypatch.setattr(obj, name, forbidden)
    monkeypatch.setattr(config, 'load_config', lambda: multi)
    assert inspect.main(['--inspect', '--anchor', key, '--archive', str(archive), '--json']) == 1
    output = capsys.readouterr()
    assert not output.err
    assert not any(s in output.out for s in (str(archive), str(Path.home()), key, 'water', 'fixture',
                                             'synthetic-private-error', 'batch:123', 'part-'))
    result = json.loads(output.out)
    codes = _codes(result)
    assert {'index_binding_missing', 'current_root_event_missing', 'original_root_query_unverified',
            'event_sequence_rollback', 'archive_provenance_unverified', 'scheduler_cluster_unknown',
            'instance_history_missing', 'undispatched_error_unexplained', 'dispatch_unresolved'} <= codes
    assert not {'retirement_anchor_unverified', 'error_record_conflict', 'read_set_unverified',
                'historical_writers_unverified', 'closed_tree_unverified', 'attempt_unreadable'} & codes
    counts = result['counts']
    assert counts['indexed_studies'] == 2 and counts['attempts'] == 5 and counts['retirement_jobs'] == 1
    assert counts['matching_registration_bytes'] == counts['current_writer_files'] > 0
    assert counts['local_ledger_comparisons'] == counts['backup_ledger_comparisons'] == 4
    assert counts['error_records'] == counts['errors_correlated_locally'] == 4
    assert counts['local_terminal_records'] == 2
    assert {'local_account_unverified', 'retirement_site_unverified'} <= codes
    rows = [r for r in result['attempts'] if r['scheduler'] == 'slurm']
    assert [(r['classification'], r['outcome']) for r in rows] == [
        ('existing_manual', 'submitted'), ('reserved', 'unresolved'),
        ('unconsumed', 'not_started'), ('unconsumed', 'not_started')]
    assert sum('undispatched_error_unexplained' in r['findings'] for r in rows) == 3
    assert before == (snapshot(Path.home()), snapshot(tmp_path))
    assert (folders[1] / '.submit-claim').exists()


@pytest.mark.parametrize('damage,reason', [
    ('forged', 'error_record_conflict'), ('journal', 'error_record_conflict'),
    ('activity', 'undispatched_fields_conflict'), ('receipt', 'undispatched_fields_conflict'),
    ('unknown', 'dispatch_unresolved'), ('ledger', 'current_ledger_unverified'),
    ('missing-pair', 'writer_pair_missing'), ('missing-study', 'unregistered_sibling'),
    ('malformed', 'submission_audit_unverified'), ('replacement', 'index_chronology_conflict')])
def test_independent_evidence_damage(multi, mixed, damage, reason, tmp_path):
    key, archive, folders = mixed
    leaf = folders[0].parent.parent
    bucket = history._base() / 'manual-writers' / history._key(leaf)
    if damage == 'missing-pair':
        next(bucket.glob('*.complete.json')).unlink()
    elif damage == 'missing-study':
        bucket.rename(tmp_path / 'removed')
    elif damage == 'replacement':
        path = history._base() / inspect.INDEX
        old = path.rename(tmp_path / 'saved')
        path.write_bytes(old.read_bytes())
    elif damage == 'ledger':
        ledger = Path(multi['_config_dir']) / 'budget-batch.json'
        data = disk.decode(ledger.read_bytes())
        data['attempts'][folders[2].name] = data['attempts'][folders[1].name]
        ledger.write_bytes(disk.encode(data))
    elif damage == 'malformed':
        (folders[1] / 'submission-summary.json').write_bytes(b'{"duplicate":1,"duplicate":1}')
    elif damage == 'journal':
        journal = leaf / 'journal.jsonl'
        journal.write_bytes(b''.join(line for line in journal.read_bytes().splitlines(keepends=True)
                                     if disk.decode(line)['action'] != 'ssh_error'))
    else:
        path = folders[2] / 'status.json'
        data = disk.decode(path.read_bytes())
        if damage == 'activity':
            data['scheduler_residue'] = True
        elif damage == 'receipt':
            data['receipts'] = {'start': {'job_id': '999'}}
        elif damage == 'unknown':
            data['state'] = 'unknown'
        else:
            data['ssh_error']['stderr'] = 'different'
        path.write_bytes(disk.encode(data))
    before = snapshot(Path.home()), snapshot(leaf)
    result = inspect.inspect(multi, key, archive)
    assert {reason, 'scheduler_cluster_unknown', 'archive_provenance_unverified'} <= _codes(result)
    assert result['counts']['attempts'] == 5
    if damage == 'unknown':
        assert any(r.get('state') == 'unknown' and 'dispatch_unresolved' in r['findings']
                   for r in result['attempts'])
    assert before == (snapshot(Path.home()), snapshot(leaf))


def test_self_consistent_replacement_and_omission_are_not_proof(
        cfg, older_sibling, historical, tmp_path, monkeypatch):
    root, key, bucket, _, _ = historical
    folder, _ = older_sibling
    other = history._key(folder.parent.parent)
    first = _deployment(tmp_path / 'copy', cfg)
    second = _deployment(tmp_path / 'replacement', cfg)
    omitted = _deployment(tmp_path / 'omission', cfg, omit=other)
    # Even with kernel times *before* retirement, identical bytes and
    # independently regenerated manifests, the full copies prove no origin.
    proposal = retire.review(cfg, key, EMPTY)
    retire.review(cfg, key, EMPTY, seal=proposal['proposal_sha256'], quote='Synthetic retirement')
    monkeypatch.setattr(events, 'event_store_uuid', lambda dev: 'b' * 32)
    monkeypatch.setattr(history, '_birth_ns', lambda fd: os.fstat(fd).st_ctime_ns)
    # Keep the same synthetic event store across scans, even if the second
    # scan starts more than a second after sealing the retirement.
    monkeypatch.setattr(legacy._DarwinEvents, 'get_id', lambda self, dev, seconds: 5)
    original = inspect.inspect(cfg, key, first)
    replacement = inspect.inspect(cfg, key, second)
    assert original == replacement
    assert 'expiry_not_established' in _codes(original)
    assert original['counts']['deployment_documents'] == 4
    assert original['counts']['matching_registration_bytes'] > len(list(bucket.iterdir()))
    assert {'archive_provenance_unverified', 'historical_membership_unverified'} <= _codes(original)
    lost = inspect.inspect(cfg, key, omitted)
    assert lost['counts']['additional_unindexed_records'] > 0
    assert 'historical_membership_unverified' in _codes(lost)
    # Remove the unsealed sibling from all mutable lists as well. No surviving
    # byte in the local copy can tell a never-present study from this history.
    (bucket.parent / other).rename(tmp_path / 'missing-bucket')
    folder.parent.parent.rename(tmp_path / 'missing-study')
    hidden = inspect.inspect(cfg, key, omitted)
    assert hidden['counts']['sibling_studies'] == 1
    assert 'archive_member_not_in_current' not in _codes(hidden)
    assert 'historical_membership_unverified' in _codes(hidden)
    assert not (history._base() / history.REGISTRY).exists()


@pytest.mark.parametrize('damage,code', [
    ('redirect', 'backup_unreadable'), ('link', 'backup_index_unreadable'),
    ('duplicate', 'manifest_unverified'), ('escape', 'backup_writer_invalid'),
    ('changed', 'read_set_unverified'), ('unpaired', 'indexed_backup_member_missing'),
    ('missing', 'indexed_backup_group_missing'), ('volume', 'backup_unreadable'),
    ('manifest', 'manifest_digest_conflict')])
def test_archive_is_untrusted_even_on_a_matching_volume(cfg, historical, tmp_path, monkeypatch, damage, code):
    root, key, bucket, _, _ = historical
    monkeypatch.setattr(events, 'event_store_uuid', lambda dev: 'e' * 32)
    archive = _deployment(tmp_path / 'saved', cfg)
    backup = archive / 'backup'
    copied = backup / 'ledger-manual-writers' / key
    doc = archive / 'before.json'
    if damage == 'volume':
        fingerprint = records._fingerprint
        inode = backup.stat().st_ino

        def other_device(info):
            value = fingerprint(info)
            return (value[0] + 1, *value[1:]) if info.st_ino == inode else value

        monkeypatch.setattr(records, '_fingerprint', other_device)
    if damage == 'manifest':
        items = disk.decode(doc.read_bytes())
        items['ledger-' + inspect.INDEX] = 'f' * 64
        doc.write_bytes(disk.encode(items))
    if damage == 'redirect':
        backup.rename(tmp_path / 'elsewhere')
        backup.symlink_to(tmp_path / 'elsewhere')
    if damage == 'link':
        os.link(backup / ('ledger-' + inspect.INDEX), tmp_path / 'alias')
    if damage == 'duplicate':
        doc.write_bytes(b'{"ok":true,"ok":true}')
    if damage == 'escape':
        path = next(copied.glob('*.claim.json'))
        row = disk.decode(path.read_bytes())
        row['study_path'] = str(tmp_path / '..' / 'private-location')
        path.write_bytes(disk.encode(row))
    if damage == 'changed':
        original = inspect.compare

        def rotate(*args):
            original(*args)
            saved = doc.rename(tmp_path / 'saved-document')
            doc.write_bytes(saved.read_bytes())

        monkeypatch.setattr(inspect, 'compare', rotate)
    if damage == 'unpaired':
        next(copied.glob('*.complete.json')).unlink()
    if damage == 'missing':
        copied.rename(tmp_path / 'missing')
    result = inspect.inspect(cfg, key, archive)
    assert {code, 'archive_provenance_unverified'} <= _codes(result)
    assert str(tmp_path) not in json.dumps(result)


@pytest.mark.parametrize('case,code', [
    ('absent', 'original_root_event_missing'), ('incomplete', 'event_stream_incomplete'),
    ('bad-flag', 'root_event_identity_conflict'), ('binding', 'index_binding_conflict'),
    ('generation', 'generation_changed')])
def test_original_probe_is_distinct_from_incomplete_or_conflicting_evidence(
        cfg, expired, tmp_path, monkeypatch, case, code):
    root, key, _, _, _ = expired
    monkeypatch.setattr(legacy._DarwinEvents, 'get_id', lambda *args: 9999)
    if case == 'incomplete':
        def fail(*args, **kwargs):
            raise ValueError('private stream error')
        monkeypatch.setattr(legacy._DarwinEvents, 'read_ids', fail)
    elif case == 'bad-flag':
        monkeypatch.setattr(legacy._DarwinEvents, 'read_ids',
                            lambda self, scope, *a, **kw: [(scope, 10, 0x1000)])
    elif case == 'binding':
        monkeypatch.setattr(events, 'event_store_uuid', lambda dev: 'c' * 32)
    elif case == 'generation':
        generations = iter(['a' * 32, 'a' * 32, 'b' * 32])
        monkeypatch.setattr(events, 'event_store_uuid', lambda dev: next(generations, 'b' * 32))
    result = inspect.inspect(cfg, key, tmp_path / 'absent')
    codes = _codes(result)
    assert code in codes and 'private stream error' not in json.dumps(result)
    if case in ('binding', 'incomplete', 'bad-flag'):
        assert 'original_root_event_missing' not in codes
    if case == 'binding':
        assert 'index_binding_missing' not in codes


@pytest.mark.parametrize('older_sibling', [('peer', '123.fixture'), ('peer', '123.other')], indirect=True)
@pytest.mark.parametrize('expired', ['cohort'], indirect=True)
def test_account_alias_and_server_are_distinct_dimensions(cfg, older_sibling, expired, tmp_path):
    root, key, _, _, _ = expired
    result = inspect.inspect(cfg, key, tmp_path / 'absent')
    same = state.read(older_sibling[0])['job_id'].endswith('.fixture')
    assert ('possible_job_identity_reuse' in _codes(result)) == same
    assert result['counts']['distinct_job_keys'] == (1 if same else 2)


def test_single_export_cannot_fill_missing_cluster_and_duplicates_survive(mixed, multi):
    key, archive, folders = mixed
    export = archive / 'slurm-history' / 'batch' / '123.psv'
    export.parent.mkdir(parents=True)
    row = (f'local|123|{folders[0].name}|fixture|77|2001-01-01T00:00:00|Unknown|Unknown|CANCELLED|0|0\n')
    for raw, code in [(row, 'instance_coverage_unverified'), (row + row, 'multiple_accounting_instances'),
                      (row[:-1], 'instance_history_incomplete'), (row.replace('CANCELLED', 'FAILED'),
                                                                 'instance_history_conflict')]:
        export.write_text(raw)
        result = inspect.inspect(multi, key, archive)
        assert {code, 'scheduler_cluster_unknown'} <= _codes(result)
        if raw == row:
            assert result['counts']['single_unverified_history_rows'] == 1
        assert disk.decode((folders[0] / 'submission.json').read_bytes())['scheduler_cluster'] is None


def test_cli_refuses_publication_and_does_not_echo_errors(monkeypatch, capsys, tmp_path):
    def unavailable():
        raise ValueError('private config data')

    monkeypatch.setattr(config, 'load_config', unavailable)
    args = ['--inspect', '--anchor', 'private-value', '--archive', str(tmp_path / 'private-folder'), '--json']
    with pytest.raises(SystemExit) as exc:
        inspect.main(args + ['--seal-sha256', 'private-digest'])
    assert exc.value.code == 2 and 'private' not in capsys.readouterr().err
    assert inspect.main(args) == 1
    output = capsys.readouterr()
    assert not output.err and 'private' not in output.out
    assert 'configuration_unavailable' in _codes(json.loads(output.out))


def test_no_config_expansion_even_if_replaced_after_read(mixed, multi, monkeypatch):
    key, archive, _ = mixed
    target = Path(multi['clusters']['default']['ssh']['config_file'])
    original = inspect.deployment

    def rotate(*args):
        result = original(*args)
        target.write_text('Include other-config\n')
        return result

    def forbidden(*args, **kwargs):
        pytest.fail('Offline inspection may not run even a local SSH expansion')

    monkeypatch.setattr(inspect, 'deployment', rotate)
    for obj, name in [(config, 'ssh_identity'), (config, 'cached_ssh_identity'), (subprocess, 'Popen'),
                      (records, 'account_identity'), (retire, '_sites'), (history, '_terminal')]:
        monkeypatch.setattr(obj, name, forbidden)
    result = inspect.inspect(multi, key, archive)
    assert {'read_set_unverified', 'retirement_site_unverified', 'local_account_unverified',
            'scheduler_cluster_unknown'} <= _codes(result)
    assert result['counts']['local_terminal_records'] == 2
    monkeypatch.setattr(inspect, 'deployment', original)
    assert 'static_config_unverified' in _codes(inspect.inspect(multi, key, archive))


def test_empty_indices_and_removed_site_are_independent(mixed, multi):
    key, archive, _ = mixed
    (history._base() / inspect.INDEX).write_bytes(b'')
    (archive / 'backup' / ('ledger-' + inspect.INDEX)).write_bytes(b'')
    multi['clusters'].pop('batch')
    result = inspect.inspect(multi, key, archive)
    assert {'index_invalid', 'backup_index_invalid', 'original_site_unverified',
            'scheduler_cluster_unknown', 'dispatch_unresolved'} <= _codes(result)
    assert result['counts']['attempts'] == 5
    assert result['counts']['local_ledger_comparisons'] == 4


@pytest.mark.parametrize('variant', ['unavailable', 'empty', 'absent'])
def test_membership_does_not_depend_on_native_service(cfg, historical, tmp_path, monkeypatch, variant):
    root, key, bucket, _, _ = historical
    archive = _deployment(tmp_path / 'saved', cfg)
    next((archive / 'backup' / 'ledger-manual-writers' / key).glob('*.claim.json')).unlink()
    index = history._base() / inspect.INDEX

    def offline():
        raise OSError('synthetic missing service')

    monkeypatch.setattr(legacy, '_DarwinEvents', offline)
    monkeypatch.setattr(events, 'event_store_uuid', lambda dev: None)
    if variant == 'empty':
        index.write_bytes(b'')
    elif variant == 'absent':
        index.rename(tmp_path / 'removed-index')
    result = inspect.inspect(cfg, key, archive)
    codes = _codes(result)
    counts = result['counts']
    assert not counts.get('unindexed_studies') and not counts.get('additional_unindexed_records')
    assert counts['attempts'] == 1
    if variant == 'unavailable':
        assert counts['indexed_studies'] == 1
        assert {'indexed_backup_member_missing', 'native_service_unavailable', 'sequence_unavailable'} <= codes
    else:
        assert counts['membership_unknown_studies'] == 1 and 'index_membership_unverified' in codes
        assert ('index_invalid' if variant == 'empty' else 'index_missing') in codes


def test_prepared_member_with_approval_consumption_is_never_a_clearance(multi, mixed):
    key, archive, folders = mixed
    prepared = folders[-1]
    approvals = prepared.parent.parent / 'approvals'
    approvals.mkdir(exist_ok=True)
    marker = dict(schema='ag-approval-used/1', attempts=[prepared.name], id='synthetic')
    (approvals / 'synthetic.used').write_bytes(disk.encode(marker))
    result = inspect.inspect(multi, key, archive)
    assert 'prepared_approval_consumed' in _codes(result)
    assert any('prepared_approval_consumed' in r['findings'] and r['state'] == 'prepared'
               for r in result['attempts'])
    assert not (prepared / '.submit-claim').exists()


def test_replay_under_another_root_cannot_borrow_a_retirement(cfg, expired, tmp_path):
    leaf, key, _, _, _ = expired
    archive = _deployment(tmp_path / 'copy', cfg)
    other = tmp_path / 'replacement'
    shutil.copytree(leaf.parent, other)
    cfg['local']['studies_root'] = str(other)
    result = inspect.inspect(cfg, key, archive)
    assert {'retirement_anchor_unverified', 'indexed_study_missing',
            'unregistered_sibling'} <= _codes(result)
    assert not result['counts'].get('retirement_jobs')
