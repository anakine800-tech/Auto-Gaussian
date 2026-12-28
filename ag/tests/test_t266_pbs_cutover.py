"""Synthetic installation/cutover evidence and a fake PBS service in an isolated HOME."""
from contextlib import nullcontext
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import time
from uuid import uuid4

import pytest

from ag import _autonomy_store as disk, _pbs_cutover_archive as archive, _pbs_legacy_directories as legacy
from ag import attempt, autonomy, config, study, submit
from ag import autonomy_submission as records, pbs_cutover_origin as origin, pbs_history_review as history
from ag import pbs_retirement as retire
from ag.transport import Result
from test_core import cfg, INPUT, Fake, allow  # noqa: F401
from test_slurm import multi  # noqa: F401
from test_pbs_retirement import historical, EMPTY  # noqa: F401
from test_t263_pbs_history_review import _finish, _sibling_entries, older_sibling, separate_synthetic_writes  # noqa: F401


def _now():
    return datetime.now(timezone.utc).isoformat()


def _execution(index, raw):
    digest = sha256(raw).hexdigest()
    result = dict(indexed_objects=len(disk.decode(raw)['events']), installed=True, placements=1, sha256=digest)
    cwd = Path('/fixture/合成 staging')
    command = ['/bin/zsh', '-lc', f"'{cwd}/.venv/bin/python' -B -m ag.pbs_legacy_index --install {digest}"]
    stamp = index.stat().st_ctime_ns // 10**6
    end = stamp + 2
    item = dict(type='CommandExecution', status='completed', id='exec-' + str(uuid4()),
                source='unified_exec_startup', command=command, cwd=cwd.as_uri(),
                aggregated_output=json.dumps(result, sort_keys=True) + '\n', exit_code=0)
    return dict(type='event_msg', timestamp=datetime.fromtimestamp(end / 1000, timezone.utc).isoformat(),
                payload=dict(type='item_completed', item=item, started_at_ms=stamp - 250, completed_at_ms=end,
                             thread_id=str(uuid4()), turn_id=str(uuid4())))


def _digest(path):
    if path.is_file():
        return dict(sha256=sha256(path.read_bytes()).hexdigest())
    digest, count = sha256(), 0
    for base, dirs, files in os.walk(path):
        dirs.sort()
        for name in sorted(dirs + files):
            item = Path(base) / name
            label = 'directory' if item.is_dir() else sha256(item.read_bytes()).hexdigest()
            digest.update(os.fsencode(item.relative_to(path)) + b'\0' + label.encode() + b'\0')
            count += 1
    return dict(sha256=digest.hexdigest(), entries=count)


def _archive(cfg, root, base, cutover, extra=(), *, append=False):
    backup = cutover.parent / 'backup'
    backup.mkdir()
    original = {}
    preserved = {}
    for name in ('pbs-legacy-event-index.json', 'manual-writers', 'autonomy-studies',
                 'autonomy-reservations', *extra):
        path = base / name
        label = 'ledger-' + name
        copy = backup / label
        if path.is_file():
            shutil.copyfile(path, copy)
        else:
            path.mkdir(exist_ok=True)
            shutil.copytree(path, copy)
        original[label] = dict(source=str(path), copy=str(copy), **_digest(path))
        preserved[label] = original[label]['sha256']
    for parent in (cutover, cutover.parent):
        (parent / 'before.json').write_bytes(disk.encode(dict(backups=original)))
    if append:
        # A newer writer registered after backup but before the cutover audit.
        study.init(cfg, 'newer')
        with autonomy.manual_write_guard(cfg, 'newer', action='prepare'):
            pass
    rows = []
    count = 0
    for bucket in (base / 'manual-writers').iterdir():
        claims = list(bucket.glob('*.claim.json'))
        count += len(claims)
        rows.append(dict(source='manual_writer_group', registration_group=bucket.name,
                         claim_count=len(claims), claimed_study_path=disk.decode(claims[0].read_bytes())['study_path'],
                         stage='registered_study_verified', classification='verified',
                         location=str(bucket), required_studies_root=str(root)))
    totals = dict(additional_files=2 * int(append), additional_matched_completions=int(append),
                  original_files_verified=2 * (count - int(append)))
    preserved['ledger-manual-writers'] = totals
    (cutover / 'preserved.json').write_bytes(disk.encode(preserved))
    (cutover / 'ledger-at-start.json').write_bytes(disk.encode(
        dict(outstanding=[], time=_now(), writer_registration=totals)))
    site = records.account_identity(config.select_cluster(cfg, 'default'))
    audit = dict(schema='ag-reservation-audit/1', ok=True, coverage=dict(complete=True, errors=[]), records=rows,
                 failed_count=0, action_permitted=False,
                 pbs=dict(cluster='default', account_sha256=site, scheduler_queried=False))
    (cutover / 'default-audit.json').write_bytes(disk.encode(audit))
    (cutover / 'completed.json').write_bytes(disk.encode(dict(time=_now(), studies_root=str(root), default_audit=True)))


@pytest.fixture
def original(cfg, tmp_path, monkeypatch, older_sibling, historical, request):
    path, key, bucket, account, anchor = historical
    folder, auth = older_sibling
    _finish(next(path.glob('attempts/*/status.json')).parent, '123.fixture')
    base = history._base()
    index = base / 'pbs-legacy-event-index.json'
    data = disk.decode(index.read_bytes())
    for pos, item in enumerate(_sibling_entries(folder, auth, monkeypatch), 200):
        data['events'][history._key(item)] = [pos]
    time.sleep(.025)
    raw = disk.encode(data)
    index.write_bytes(raw)
    monkeypatch.setattr(history, '_birth_ns', lambda fd: os.fstat(fd).st_ctime_ns)
    time.sleep(.025)
    execution = tmp_path / 'install.jsonl'
    execution.write_bytes(disk.encode({'type': 'unrelated'}) + disk.encode(_execution(index, raw)))
    cutover = tmp_path / 'deploy' / 'cutover-2'
    cutover.mkdir(parents=True)
    mutation = getattr(request, 'param', '')
    _archive(cfg, path.parent, base, cutover, append=mutation == 'appended')
    if mutation == 'old-manifest':
        for parent in (cutover, cutover.parent):
            target = parent / 'before.json'
            altered = disk.decode(target.read_bytes())
            altered['backups']['ledger-manual-writers']['sha256'] = '0' * 64
            target.write_bytes(disk.encode(altered))
    elif mutation == 'old-audit':
        target = cutover / 'default-audit.json'
        altered = disk.decode(target.read_bytes())
        altered['records'].pop()
        target.write_bytes(disk.encode(altered))
    elif mutation == 'additional':
        target = cutover / 'ledger-at-start.json'
        altered = disk.decode(target.read_bytes())
        altered['writer_registration']['additional_files'] += 2
        target.write_bytes(disk.encode(altered))
    elif mutation == 'old-install':
        execution.write_bytes(disk.encode(_execution(index, raw)) * 2)
    elif mutation == 'wrong-clock':
        event = _execution(index, raw)
        event['payload']['started_at_ms'] = event['payload']['completed_at_ms'] - 1
        execution.write_bytes(disk.encode(event))
    initial = legacy.volume_path
    globals_ = {p.stat().st_ino: str(p).lstrip('/') for p in
                (base / 'autonomy-studies', base / 'autonomy-reservations')}

    def volume(fd):
        stat = os.fstat(fd)
        if stat.st_ino in globals_:
            return globals_[stat.st_ino], stat.st_dev
        return initial(fd)

    monkeypatch.setattr(legacy, 'volume_path', volume)
    time.sleep(.025)
    proposal = retire.review(cfg, key, EMPTY)
    retire.review(cfg, key, EMPTY, seal=proposal['proposal_sha256'], quote='Synthetic prior retirement')

    class Lost:
        def read_ids(self, *args, **kwargs):
            return []

    monkeypatch.setattr(legacy, '_DarwinEvents', Lost)
    return dict(anchor=key, installation=execution, cutover=cutover), path, folder, anchor, account


def _seal(cfg, args):
    result = origin.review(cfg, **args)
    assert not result['action_permitted'] and not result['sealed']
    return origin.review(cfg, **args, seal=result['proposal_sha256'], quote='Synthetic exact approval')


def test_complete_install_restores_only_directory_resolution(cfg, original, monkeypatch):
    args, path, sibling, anchor, account = original
    index = history._base() / 'pbs-legacy-event-index.json'
    snapshot = [p.read_bytes() for p in (index, anchor)]
    with pytest.raises(legacy._MissingOriginalEvent):
        records.read_pbs_reservations(cfg, retirement=retire.live_verifier(cfg))
    with pytest.raises(ValueError):
        history.review(cfg, args['anchor'])
    monkeypatch.setattr(legacy, '_DarwinEvents', lambda: pytest.fail('Queried expired history'))
    sealed = _seal(cfg, args)
    assert sealed['sealed'] and not sealed['action_permitted']
    assert {row['identity']['study_key'] for row in sealed['proposal']['groups']} == {
        args['anchor'], history._key(sibling.parent.parent)}
    assert snapshot == [p.read_bytes() for p in (index, anchor)]
    monkeypatch.setattr(archive, '_execution', lambda *a: pytest.fail('Decoded archive on a regular read'))
    audit = records.audit_reservations(cfg, pbs_cluster='default')
    assert audit['ok'] and audit['coverage']['complete'] and not audit['action_permitted']
    assert audit['pbs']['retirement_requires_live_census']
    with pytest.raises(ValueError):
        records.read_pbs_reservations(cfg, retirement=retire.Verifier(cfg, offline=True))
    assert records.read_pbs_reservations(cfg, retirement=retire.live_verifier(cfg))['placements'] == []
    account.active[0]['job_id'] = '123.fixture'
    with pytest.raises(ValueError, match='live PBS job'):
        retire.live_verifier(cfg)


@pytest.mark.parametrize('change', ['duplicate', 'wrong-count', 'different-command', 'different-working-dir',
                                    'skew', 'failed', 'missing', 'float', 'wrapping'])
def test_exact_original_install_execution(tmp_path, change):
    file = tmp_path / 'synthetic.json'
    raw = disk.encode(dict(events={'fingerprint': [77]}))
    file.write_bytes(raw)
    value = _execution(file, raw)
    payload = value['payload']
    item = payload['item']
    if change == 'wrong-count':
        item['aggregated_output'] = item['aggregated_output'].replace('objects": 1', 'objects": 2')
    if change == 'different-command':
        item['command'][2] += ' && echo synthetic'
    if change == 'different-working-dir':
        item['cwd'] += '/other'
    if change == 'skew':
        payload['completed_at_ms'] += 2
    if change == 'failed':
        item['exit_code'] = 1
    if change == 'float':
        item['exit_code'] = 0.0
    if change == 'missing':
        item.pop('source')
    if change == 'wrapping':
        value = {'type': 'response_item', 'message': value}
    data = disk.encode(value) * (2 if change == 'duplicate' else 1)
    with pytest.raises(ValueError, match='one verified'):
        archive._execution(data, sha256(raw).hexdigest(), 1)


@pytest.mark.parametrize('original', ['appended'], indirect=True)
def test_conservative_sibling_and_unchanged_submission_guard(cfg, original, monkeypatch, tmp_path):
    args, path, sibling, *_ = original
    _seal(cfg, args)
    with pytest.raises(FileExistsError):
        origin.review(cfg, **args)
    with pytest.raises(ValueError):
        with autonomy.manual_write_guard(cfg, sibling.parent.parent.name, action='submit', attempt_ids=[sibling.name]):
            pytest.fail('Directory origin unexpectedly conferred manual write privileges')
    study.init(cfg, 'prior')
    with monkeypatch.context() as old:
        old.setattr(autonomy, 'manual_write_guard', lambda *a, **k: nullcontext())
        sent = attempt.prepare(cfg, method_basis='Synthetic', study_name='prior', template='gaussian',
                               input_path=tmp_path / 'water.gjf', tier='simple', walltime='00:30:00', label='sp')
        allow(old)
        fake = Fake(cfg)
        fake.qsub = Result(0, '789.fixture\n')
        submit.submit(cfg, [sent['attempt_id']], fake)
    row, = records.read_pbs_reservations(cfg, retirement=retire.live_verifier(cfg))['placements']
    assert (row['attempt_id'], row['cores']) == (sent['attempt_id'], 8)


@pytest.mark.parametrize('change', ['unconfirmed', 'linked', 'changed-origin'])
def test_half_publication_remains_blocked(cfg, original, monkeypatch, change):
    args, path, sibling, *_ = original
    link = os.link

    def interrupt(source, name, **kw):
        if source == origin.PENDING:
            if change == 'unconfirmed':
                raise OSError('Synthetic interrupted activation')
            link(source, name, **kw)
            if change == 'linked':
                raise OSError('Synthetic interruption with two names')
            status = sibling / 'status.json'
            status.write_bytes(status.read_bytes())
        else:
            link(source, name, **kw)

    monkeypatch.setattr(os, 'link', interrupt)
    with pytest.raises(ValueError, match='publication unverified'):
        _seal(cfg, args)
    assert (history._base() / origin.REGISTRY / origin.PENDING).exists()
    with pytest.raises(ValueError, match='incomplete'):
        records.read_pbs_reservations(cfg, retirement=retire.live_verifier(cfg))


@pytest.mark.parametrize('change', ['receipt', 'clipboard', 'later', 'backup', 'missing-both', 'removed-group'])
def test_preserve_conflicts_and_omissions(cfg, original, tmp_path, change):
    args, path, sibling, anchor, _ = original
    folder = sibling.parent.parent
    bucket = history._base() / 'manual-writers' / history._key(folder)
    copy = args['cutover'].parent / 'backup' / 'ledger-manual-writers' / bucket.name
    if change == 'receipt':
        anchor.write_bytes(anchor.read_bytes() + b' ')
    if change == 'clipboard':
        f = args['installation']
        f.rename(tmp_path / 'saved')
        shutil.copyfile(tmp_path / 'saved', f)
    if change == 'later':
        (folder / 'added').write_bytes(b'new')
    if change == 'backup':
        f = next(copy.glob('*.complete.json'))
        f.write_bytes(f.read_bytes())
    if change == 'missing-both':
        bucket.rename(tmp_path / 'saved')
        copy.rename(tmp_path / 'other')
    if change == 'removed-group':
        folder.rename(tmp_path / 'gone')
        bucket.rename(tmp_path / 'saved')
    with pytest.raises((ValueError, OSError)):
        origin.review(cfg, **args)
    assert not (history._base() / origin.REGISTRY).exists()


def test_refuses_last_moment_rewrite_and_no_partial_balance(cfg, original, monkeypatch):
    args, path, sibling, *_ = original
    _seal(cfg, args)
    verify = records._EvidenceReads.verify
    touched = []

    def change(reads, **kwargs):
        verify(reads, **kwargs)
        if reads.cutover and not touched:
            target = sibling / 'status.json'
            touched.append(target)
            target.write_bytes(target.read_bytes())

    monkeypatch.setattr(records._EvidenceReads, 'verify', change)
    with pytest.raises(ValueError, match='Cutover original changed'):
        records.read_pbs_reservations(cfg, retirement=retire.live_verifier(cfg))
    assert touched
    result = records.audit_reservations(cfg, pbs_cluster='default')
    assert not result['ok'] and not result['coverage']['complete']
    assert result['pbs']['local_placements'] is None and not result['action_permitted']


def test_confirmation_and_reinstall_are_distinct(cfg, original):
    args, *_ = original
    proposal = origin.review(cfg, **args)
    with pytest.raises(ValueError, match='proposal differs'):
        origin.review(cfg, **args, seal='0' * 64, quote='Synthetic')
    with pytest.raises(ValueError):
        origin.review(cfg, **args, seal=proposal['proposal_sha256'], quote=' ')
    assert not (history._base() / origin.REGISTRY).exists()
    file = history._base() / 'pbs-legacy-event-index.json'
    file.write_bytes(file.read_bytes())
    with pytest.raises(ValueError):
        origin.review(cfg, **args, seal=proposal['proposal_sha256'], quote='Synthetic')


def test_mixed_scheduler_does_not_resolve_reservations(multi, tmp_path, monkeypatch):
    from ag import _pbs_cutover_evidence as origins, _study_directory, journal, state, status, transport
    from test_slurm import SlurmFake, prepare

    allow(monkeypatch)
    monkeypatch.setattr(config, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    base = history._base()
    base.mkdir(parents=True, exist_ok=True)
    multi['_config_dir'] = str(base)
    first, failed, prepared = [prepare(multi, tmp_path, label=f'sp{n}')[0] for n in range(3)]
    fake = SlurmFake(config.select_cluster(multi, 'batch'))
    fake.qsub = Result(stdout='123\n')  # Original scheduler did not return a cluster suffix.
    submit.submit(multi, [first.name], fake)
    fake.fail = 'create_attempt'
    with pytest.raises(transport.TransportError):
        submit.submit(multi, [failed.name], fake)
    fake.fail = None
    error = dict(at=_now(), stderr='synthetic transport interruption')
    for folder in (first, failed, prepared):
        state.write(folder, state.read(folder)['state'], ssh_error=error)
        journal.append(folder.parent.parent, 'ssh_error', folder.name, 'error', error)
    time.sleep(.025)
    end = time.time_ns()
    fake.accounting = Result(stdout=f'123|{first.name}|fixture|CANCELLED by 42|0:15|00:10:00|8\n')
    assert status.check(multi, first, fake)['state'] == 'finished'
    root = first.parent.parent.parent
    cutover = tmp_path / 'deploy' / 'cutover-1'
    cutover.mkdir(parents=True)
    ledger = base / 'budget-batch.json'
    _archive(multi, root, base, cutover, [ledger.name])
    time.sleep(.025)
    frozen = {p: p.read_bytes() for p in (ledger, first / '.submit-claim', failed / '.submit-claim')}
    monkeypatch.setattr(_study_directory, '_attributes', lambda fd, *a:
                        (b'x' * 16,) if a[-1] == '16s' else (1, 0, root.parent.stat().st_ino, 1, 0))
    monkeypatch.setattr(_study_directory, 'apfs_object_digest', lambda fd, ino: f'{ino:064x}')
    windows = {f.name: [(0, end)] for f in (first, failed, prepared)}
    with records._capture_reads() as reads:
        evidence = origins._Originals(root, reads, retire.Verifier(multi, offline=True))
        evidence.cutover, evidence.sealed, evidence.birth, evidence.changed = cutover, time.time_ns(), time.time_ns(), 1
        rows = [evidence._other_scheduler(f, *attempt.local_record(f), windows) for f in (first, failed, prepared)]
        assert [row['outcome'] for row in rows] == ['submitted', 'unresolved', 'not_started']
        assert not any(row['authorization_or_release'] for row in rows)
        manifest, current, job = attempt.local_record(prepared)
        with pytest.raises(ValueError, match='Undispatched'):
            evidence._other_scheduler(prepared, manifest, dict(current, scheduler_state='R'), job, windows)
        with pytest.raises(ValueError, match='batch observation'):
            evidence._other_scheduler(prepared, manifest, dict(current, ssh_error=dict(error, stderr='other')),
                                      job, windows)
        with pytest.raises(ValueError, match='batch observation'):
            evidence._other_scheduler(prepared, manifest, current, job, {prepared.name: [(0, 1)]})
    assert records.audit(failed)['retained_cores'] == 8
    assert all(path.read_bytes() == raw for path, raw in frozen.items())


@pytest.mark.parametrize('original', ['old-manifest', 'old-audit', 'additional', 'old-install', 'wrong-clock'],
                         indirect=True)
def test_independent_sources_must_agree_even_if_all_predate_retirement(cfg, original):
    args, *_ = original
    with pytest.raises(ValueError, match='manifest|audit|inventory|installation|window'):
        origin.review(cfg, **args)
    assert not (history._base() / origin.REGISTRY).exists()


@pytest.mark.parametrize('older_sibling', [('default', '123.fixture')], indirect=True)
def test_two_different_groups_cannot_claim_same_job(cfg, older_sibling, original):
    args, *_ = original
    with pytest.raises(ValueError, match='Duplicate historical job'):
        origin.review(cfg, **args)


def test_replaced_confirmation_and_other_volume_cannot_use_proof(cfg, original, tmp_path, monkeypatch):
    from ag import _study_directory
    args, *_ = original
    _seal(cfg, args)
    with monkeypatch.context() as changed:
        changed.setattr(_study_directory, 'apfs_object_digest', lambda *a: None)
        with pytest.raises(ValueError):
            records.read_pbs_reservations(cfg, retirement=retire.live_verifier(cfg))
    proof = history._base() / origin.REGISTRY / origin.COMMIT
    saved = proof.rename(tmp_path / 'prior')
    proof.write_bytes(saved.read_bytes())
    with pytest.raises(ValueError, match='binding'):
        records.read_pbs_reservations(cfg, retirement=retire.live_verifier(cfg))


def test_cutover_preserves_t265_final_scope_and_requires_one_live_census(cfg, original, monkeypatch):
    from ag import pbs_final_retirement as final
    args, path, sibling, *_ = original
    prior = final.review(cfg, args['anchor'])
    final.review(cfg, args['anchor'], seal=prior['proposal_sha256'], quote='Synthetic original group only')
    blocked = records.audit_reservations(cfg, pbs_cluster='default')
    assert not blocked['ok'] and blocked['pbs']['local_placements'] is None
    _seal(cfg, args)
    calls = []
    ordinary = records._manual_accounting

    def mark(cfg, folder, *a, **kw):
        calls.append(folder)
        return ordinary(cfg, folder, *a, **kw)

    monkeypatch.setattr(records, '_manual_accounting', mark)
    audit = records.audit_reservations(cfg, pbs_cluster='default')
    assert audit['ok'] and not audit['action_permitted'] and audit['pbs']['local_placements'] == []
    assert [r['group'] for r in audit['pbs']['final_retirements']] == [args['anchor']]
    assert calls == [sibling]
    fresh = retire.live_verifier(cfg)
    assert records.read_pbs_reservations(cfg, retirement=fresh)['placements'] == []
    with pytest.raises(ValueError, match='already used'):
        records.read_pbs_reservations(cfg, retirement=fresh)
    with pytest.raises(ValueError, match='census verifier'):
        records.read_pbs_reservations(cfg, retirement=retire.Verifier(cfg, offline=True))


def test_cannot_reuse_or_extend_original_census(cfg, original):
    args, *_ = original
    _seal(cfg, args)
    fresh = retire.live_verifier(cfg)
    assert records.read_pbs_reservations(cfg, retirement=fresh)['placements'] == []
    with pytest.raises(ValueError, match='already used'):
        records.read_pbs_reservations(cfg, retirement=fresh)
    delayed = retire.live_verifier(cfg)
    delayed.census_started -= 1000
    with pytest.raises(ValueError, match='fresh complete live census'):
        records.read_pbs_reservations(cfg, retirement=delayed)


def test_unregistered_sibling_cannot_claim_original_job_id(cfg, original, monkeypatch, tmp_path):
    args, _, sibling, *_ = original
    _seal(cfg, args)
    study.init(cfg, 'other')
    with monkeypatch.context() as old:
        old.setattr(autonomy, 'manual_write_guard', lambda *a, **k: nullcontext())
        sent = attempt.prepare(cfg, method_basis='Synthetic', study_name='other', template='gaussian',
                               input_path=tmp_path / 'water.gjf', tier='simple', walltime='00:30:00', label='sp')
        allow(old)
        fake = Fake(cfg)
        fake.qsub = Result(0, '456.fixture\n')
        submit.submit(cfg, [sent['attempt_id']], fake)
    with pytest.raises(ValueError, match='PBS job ownership'):
        records.read_pbs_reservations(cfg, retirement=retire.live_verifier(cfg))
    report = records.audit_reservations(cfg, pbs_cluster='default')
    assert not report['ok'] and report['pbs']['local_placements'] is None


def test_ignore_unrelated_metadata_but_reject_ambiguous_or_incomplete_archive(tmp_path):
    file = tmp_path / 'synthetic.json'
    raw = disk.encode(dict(events={'fingerprint': [77]}))
    file.write_bytes(raw)
    digest = sha256(raw).hexdigest()
    known = disk.encode(_execution(file, raw))
    lines = (disk.encode(dict(metadata='unrelated'))
             + disk.encode(dict(type='event_msg', payload=dict(type='item_completed', item=None))) + known)
    assert archive._execution(lines, digest, 1)['execution_sha256'] == sha256(known[:-1]).hexdigest()
    for damaged in [lines[:-1], lines + known, disk.encode('x' * 1024**2) + lines]:
        with pytest.raises(ValueError, match='one verified'):
            archive._execution(damaged, digest, 1)
