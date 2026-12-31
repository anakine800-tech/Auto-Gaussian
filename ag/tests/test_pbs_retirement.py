"""Exercise retirement end to end with synthetic writer events, receipts and PBS accounts."""
from copy import deepcopy
from hashlib import sha256
import json
import os
import time
from pathlib import Path

import pytest

from ag import _autonomy_store as disk, _pbs_legacy_directories as legacy
from ag import approval, attempt, autonomy_submission as accounting, config, pbs_retirement as retire
from ag import remote, state, study, submit
from ag.transport import Result
from test_core import Fake, INPUT, cfg


EMPTY = dict(manual=[], departed=[])


def foreign_job(cfg, job='202.fixture', **changes):
    name = 'another-study-001-sp'
    work = cfg['remote']['ag_root'] + '/another-study/' + name
    row = {
        'job_id': job, 'Job_Name': 'ag' + sha256(name.encode()).hexdigest()[:12],
        'Job_Owner': 'fixture@fixture', 'job_state': 'R', 'Resource_List.nodes': '1:ppn=8',
        'init_work_dir': work, 'Output_Path': 'fixture:' + work + '/job.pbs.out',
        'qtime': 'Mon Jan 01 00:00:00 2001',
    }
    return dict(row, **changes)


class Account(Fake):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.active = [foreign_job(cfg)]
        self.exit_missing = False
        self.incomplete_selector = False
        self.server = 'fixture'

    def run(self, command):
        if command.operation == 'pbs_evidence_server':
            return Result(stdout=f'Server: {self.server}\n    pbs_version = 6.1.2\n')
        if command.operation == 'pbs_inventory':
            self.qstat = Result(stdout=''.join(
                'Job Id: ' + row['job_id'] + '\n' + ''.join(
                    f'    {key} = {value}\n' for key, value in row.items() if key != 'job_id')
                for row in self.active))
        if command.operation == 'jobs' and command.text == remote.pbs_own_jobs().text:
            ids = [] if self.incomplete_selector else [row['job_id'] for row in self.active]
            return Result(stdout='\n'.join(['AG_OWNER fixture', *ids, 'AG_END', '']))
        if command.operation == 'receipt':
            if 'ag-start.json' in command.text:
                return Result(stdout=json.dumps(dict(PBS_JOBID='123.fixture', started_at='2001-01-01T00:00:00Z')))
            assert 'ag-exit.json' in command.text
            if self.exit_missing:
                return Result(stdout='absent\n')
            return Result(stdout=json.dumps(dict(PBS_JOBID='123.fixture', finished_at='2001-01-01T00:01:00Z',
                                                 returncode=0)))
        return super().run(command)


@pytest.fixture
def historical(cfg, monkeypatch, tmp_path, separate_synthetic_writes):
    from ag import _study_directory
    root = Path(cfg['local']['studies_root']) / 'old-water'
    source = tmp_path / 'water.gjf'
    source.write_text(INPUT)
    original_identity = accounting.study_identity
    remounted = False

    def identity(path, *, apfs=False):
        current = original_identity(path)
        if remounted:
            current['study_device'] += 1
            if apfs:
                current['apfs_directory_sha256'] = 'f' * 64
        return current

    monkeypatch.setattr(accounting, 'study_identity', identity)
    monkeypatch.setattr(config, 'ssh_identity', lambda _: ('fixture', 22, 'fixture'))
    study.init(cfg, root.name)
    manifest = attempt.prepare(cfg, method_basis='Synthetic test', study_name=root.name, template='gaussian',
                               input_path=source, tier='simple', walltime='00:30:00', label='sp')
    aid = manifest['attempt_id']
    auth = approval.create(cfg, root.name, [aid], 'Synthetic approval')
    submit.submit(cfg, [aid], Fake(cfg), approval_id=auth['id'])
    path = attempt.find(cfg, aid)
    state.write(path, 'finished')
    key = identity(root)['study_key']
    bucket = Path.home() / '.config/ag/manual-writers' / key
    claims = sorted(bucket.glob('*.claim.json'), key=lambda p: json.loads(p.read_bytes())['started_at'])
    events = {root.parent: [(10, 0x100)], root: [(20, 0x100)]}
    for pos, claim in enumerate(claims):
        lo = 30 + 10 * pos
        events[claim] = [(lo, 0x100)]
        events[claim.with_name(claim.name.replace('.claim.', '.complete.'))] = [(lo + 8, 0x100)]
        if json.loads(claim.read_bytes())['action'] == 'submit':
            events[path / 'submission.json'] = [(lo + 3, 0x100)]
            events[root / 'approvals' / (auth['id'] + '.used')] = [(lo + 2, 0x100)]
    identities = {p.stat().st_ino: p for p in (*events, bucket)}

    class Kernel:
        def read_ids(self, scope, dev, lo, hi, files, *, targets):
            return [(str(p).lstrip('/'), event, flags) for p, rows in events.items()
                    if files.get(str(p).lstrip('/')) == p.stat().st_ino
                    for event, flags in rows if lo <= event <= hi]

        def get_id(self, dev, seconds):
            import time
            return 1 if seconds < time.time() else 100

    monkeypatch.setattr(legacy, '_DarwinEvents', Kernel)
    monkeypatch.setattr(legacy, 'volume_path', lambda fd: (str(identities[os.fstat(fd).st_ino]).lstrip('/'),
                                                        os.fstat(fd).st_dev))
    monkeypatch.setattr(_study_directory, 'apfs_object_digest', lambda fd, ino: f'{ino:064x}')
    monkeypatch.setattr(_study_directory, '_attributes', lambda fd, *args:
                        ((b'v' * 16,) if args[-1] == '16s'
                         else (1, 2, identities[os.fstat(fd).st_ino].parent.stat().st_ino, 1, 2)))

    binds = {}

    def bind(fd, raw, fingerprint, *, create=True):
        binds[os.fstat(fd).st_ino] = (sha256(raw).hexdigest(), fingerprint)

    def matches(fd, raw, fingerprint):
        proof = binds.get(os.fstat(fd).st_ino)
        return None if proof is None else proof == (sha256(raw).hexdigest(), fingerprint)

    monkeypatch.setattr(_study_directory, 'bind_new', bind)
    monkeypatch.setattr(_study_directory, 'matches_binding', matches)
    remounted = True
    (root / 'handoff.md').write_text('Synthetic post-close documentation\n')
    index = Path.home() / '.config/ag/pbs-legacy-event-index.json'
    hints = {sha256(os.fsencode(p)).hexdigest(): [i for i, _ in rows] for p, rows in events.items()}
    index.write_bytes(disk.encode({'schema': 'ag-pbs-directory-event-index/1', 'events': hints}))
    account = Account(cfg)
    monkeypatch.setattr(retire, 'SSHTransport', lambda *args, **kwargs: account)
    seal = Path.home() / '.config/ag' / retire.REGISTRY / (key + '.json')
    return root, key, bucket, account, seal


def test_preview_and_seal_recover_account_without_changing_originals(cfg, historical):
    root, key, bucket, account, seal = historical
    original = {p.name: p.read_bytes() for p in bucket.iterdir()}
    with pytest.raises(ValueError, match='Original PBS directory evidence'):
        accounting.read_pbs_reservations(cfg)
    assertions = dict(manual=[], departed=[dict(cluster='default', job_id='303.fixture')])
    preview = retire.review(cfg, key, assertions)
    scope = preview['proposal']['scope']
    assert preview['proposal']['site_coverage']['historical_dispatch'] == 'unknown'
    assert preview['proposal']['site_coverage']['departed'] == [
        dict(cluster='default', job_id='303.fixture', observation='absent', historical_attribution='unknown')]
    assert len(scope['writers']) == len(original) // 2
    assert [item['job_id'] for item in scope['jobs']] == ['123.fixture']
    assert len(preview['proposal']['terminal']) == 1 and not seal.exists()
    with pytest.raises(ValueError, match='Reviewed retirement digest'):
        retire.review(cfg, key, assertions, seal='0' * 64, quote='Synthetic approval')
    assert not seal.exists()
    assert retire.review(cfg, key, assertions, seal=preview['proposal_sha256'], quote='Synthetic approval')['sealed']
    before = seal.read_bytes()
    with pytest.raises(FileExistsError):
        retire.review(cfg, key, assertions, seal=preview['proposal_sha256'], quote='Synthetic approval')
    assert before == seal.read_bytes() and original == {p.name: p.read_bytes() for p in bucket.iterdir()}
    verifier = retire.live_verifier(cfg)
    assert accounting.read_pbs_reservations(cfg, retirement=verifier)['placements'] == []
    assert verifier.checked == {root.name}
    audit = accounting.audit_reservations(cfg, pbs_cluster='default')
    assert audit['ok'] and audit['pbs']['retired_studies'] == [root.name]
    assert audit['pbs']['retirement_requires_live_census'] and not audit['action_permitted']


@pytest.mark.parametrize(('problem', 'message'), [
    ('unattributed', 'no verified attribution'),
    ('conflict', 'missing or conflicting ag attribution'),
    ('historical-active', 'still has a live PBS job'),
    ('no-terminal', 'Missing or mismatched historical PBS terminal'),
    ('partial-list', 'job list differs'),
    ('wrong-server', 'Live PBS server differs'),
])
def test_evidence_incompleteness_keeps_default_barrier(cfg, historical, problem, message):
    root, key, _, account, seal = historical
    if problem == 'unattributed':
        account.active[0]['init_work_dir'] = '/fixture/external'
    if problem == 'conflict':
        account.active[0]['Job_Name'] = 'different'
    if problem == 'historical-active':
        account.active[0]['job_id'] = '123.fixture'
    if problem == 'no-terminal':
        account.exit_missing = True
    if problem == 'partial-list':
        account.incomplete_selector = True
    if problem == 'wrong-server':
        account.server = 'different'
        account.active = []
    with pytest.raises(ValueError, match=message):
        retire.review(cfg, key, EMPTY)
    assert not seal.exists()
    with pytest.raises(ValueError, match='Original PBS directory evidence'):
        accounting.read_pbs_reservations(cfg)


@pytest.mark.parametrize('damage', ['record', 'rehashed-record', 'new-attempt', 'modified-asset', 'new-external-job'])
def test_seal_fails_closed_after_changes(cfg, historical, damage):
    root, key, _, account, seal = historical
    expected = retire.review(cfg, key, EMPTY)['proposal_sha256']
    retire.review(cfg, key, EMPTY, seal=expected, quote='Synthetic approval')
    if damage in {'record', 'rehashed-record'}:
        value = json.loads(seal.read_bytes())
        value['proposal']['terminal'][0]['end']['returncode'] = 1
        if damage == 'rehashed-record':
            value['proposal_sha256'] = approval.digest(value['proposal'])
        seal.write_bytes(disk.encode(value))
    if damage == 'new-attempt':
        (root / 'attempts' / 'old-water-009-sp').mkdir()
    if damage == 'modified-asset':
        (root / 'handoff.md').write_text('Another change after the seal\n')
    if damage == 'new-external-job':
        account.active.append(foreign_job(cfg, job='999.fixture', init_work_dir='/fixture/unbound'))
    with pytest.raises(ValueError, match='changed|binding|no verified attribution'):
        accounting.read_pbs_reservations(cfg, retirement=retire.live_verifier(cfg))


def routine(cfg, own):
    from test_node_targeting import policy, queue_site
    cfg['node_targeting'] = policy()
    queue_site(cfg)
    group = config.pbs_account_group(cfg, purpose='routine_target')
    return retire.RoutineCensus(cfg, group, own, time.monotonic(), None)


def test_shared_account_uses_current_inventory_without_full_attribution(cfg, historical):
    root, key, _, account, seal = historical
    digest = retire.review(cfg, key, EMPTY)['proposal_sha256']
    retire.review(cfg, key, EMPTY, seal=digest, quote='Synthetic approval')
    before = seal.read_bytes()
    account.active[0]['init_work_dir'] = '/fixture/unbound'
    active = {row['job_id']: row for row in account.active}
    with pytest.raises(ValueError, match='no verified attribution'):
        retire.live_verifier(cfg)
    sample = routine(cfg, active)
    for identity in [('0' * 64, 'fixture', active), (accounting.account_identity(cfg), 'other', active)]:
        with pytest.raises(ValueError, match='differs from routine target'):
            retire.live_verifier(sample, observed_account=identity)
    observed = (accounting.account_identity(cfg), 'fixture', active)
    with pytest.raises(ValueError, match='Global verification'):
        retire.live_verifier(cfg, observed_account=observed)
    verifier = retire.live_verifier(sample, observed_account=observed)
    assert accounting.read_pbs_reservations(cfg, retirement=verifier, target={'default'})['placements'] == []
    assert not verifier.live and not verifier.checked and verifier.covered[key].sites == {'default'}
    assert seal.read_bytes() == before


@pytest.mark.parametrize('conflict', ['old-id', 'old-name', 'old-directory', 'departed', 'new-attempt', 'seal'])
def test_shared_account_still_verifies_retirement(cfg, historical, conflict):
    root, key, _, account, seal = historical
    assertions = dict(manual=[], departed=[dict(cluster='default', job_id='303.fixture')])
    preview = retire.review(cfg, key, assertions)
    retire.review(cfg, key, assertions, seal=preview['proposal_sha256'], quote='Synthetic approval')
    job = account.active[0]
    if conflict == 'old-id':
        job['job_id'] = '123.fixture'
    elif conflict == 'old-name':
        job['Job_Name'] = preview['proposal']['scope']['jobs'][0]['job_name']
    elif conflict == 'old-directory':
        job['Variable_List'] = 'PBS_O_WORKDIR=' + cfg['remote']['ag_root'] + '/' + root.name
    elif conflict == 'departed':
        job['job_id'] = '303.fixture'
    elif conflict == 'new-attempt':
        (root / 'attempts' / 'old-water-009-sp').mkdir()
    else:
        seal.write_bytes(seal.read_bytes() + b'\n')
    observed = (accounting.account_identity(cfg), 'fixture', {job['job_id']: job})
    with pytest.raises(ValueError, match='Historical study|changed|binding'):
        proof = retire.live_verifier(routine(cfg, observed[2]), observed_account=observed)
        accounting.read_pbs_reservations(cfg, retirement=proof, target={'default'})


@pytest.mark.parametrize('problem', ['none', 'shared-retired', 'peer-departed', 'peer-incomplete'])
def test_global_mixed_retirement_verifies_every_login(cfg, monkeypatch, problem):
    # Distinct PBS logins with an identical server suffix occur in one receipt.
    entry = {key: value for key, value in cfg.items() if key not in ('local', '_config_dir')}
    peer = deepcopy(entry)
    peer['ssh']['host'] = 'fixture-peer'
    configured = dict(local=cfg['local'], _config_dir=cfg['_config_dir'], clusters=dict(default=entry, peer=peer))
    monkeypatch.setattr(config, 'ssh_identity', lambda selected: ('fixture', 22, selected['ssh']['host']))
    scope = dict(study_path='/fixture/retired-study', jobs=[
        dict(cluster='default', job_id='123.fixture', job_name='old-default'),
        dict(cluster='peer', job_id='777.fixture', job_name='old-peer'),
    ])
    sites = retire._sites(configured, scope)
    assert sites['default']['server'] == sites['peer']['server']
    assert sites['default']['account_sha256'] != sites['peer']['account_sha256']
    assertions = dict(manual=[], departed=[dict(cluster='peer', job_id='303.fixture')])
    record = dict(proposal=dict(scope=scope, sites=sites, assertions=assertions))
    registry = Path.home() / '.config/ag' / retire.REGISTRY
    registry.mkdir(parents=True)
    key = '3' * 64
    raw = b'fixture PBS retirement'
    (registry / (key + '.json')).write_bytes(raw)
    monkeypatch.setattr(retire, '_load', lambda name: (record, raw))
    monkeypatch.setattr(retire, '_transports', lambda cfg, sites: dict.fromkeys(sites))
    checked_sites = []

    def observe(cfg, name, site, transport):
        checked_sites.append(name)
        if name == 'default':
            job = foreign_job(entry, job='123.fixture' if problem == 'shared-retired' else '777.fixture')
            return {job['job_id']: job}
        assert name == 'peer'
        if problem == 'peer-incomplete':
            raise ValueError('Incomplete peer PBS account evidence')
        row = foreign_job(peer, job='303.fixture' if problem == 'peer-departed' else '414.fixture')
        return {row['job_id']: row}

    monkeypatch.setattr(retire, '_observe', observe)
    if problem == 'none':
        verifier = retire.live_verifier(configured)
        assert verifier.live == {key: sha256(raw).hexdigest()}
    else:
        with pytest.raises(ValueError, match='Historical study|A departed job|Incomplete peer'):
            retire.live_verifier(configured)
    assert checked_sites == (['default'] if problem == 'shared-retired' else ['default', 'peer'])


def test_two_sites_deduplicate_nothing_and_require_exact_external_binding(cfg, monkeypatch):
    primary = dict(server='fixture', ag_root=cfg['remote']['ag_root'])
    sites = dict(one=primary, two=primary)
    scope = dict(study_path='/fixture/retired-study', jobs=[])
    ag = foreign_job(cfg)
    external = foreign_job(cfg, Job_Name='manual-sp', init_work_dir='/fixture/manual',
                           Output_Path='fixture:/fixture/manual/out.log')
    observed = []

    def observe(cfg, name, site, transport):
        observed.append(name)
        return {ag['job_id']: ag} if name == 'one' else {external['job_id']: external}

    monkeypatch.setattr(retire, '_observe', observe)
    binding = dict(cluster='two', job=retire._projection(external), source='Synthetic author attribution')
    assertions = dict(manual=[binding], departed=[])
    accepted = retire._census(cfg, scope, sites, assertions, dict(one=None, two=None), publishing=True)
    assert accepted['one'][0]['attribution'] == 'ag'
    assert accepted['two'][0]['attribution'] == 'reviewed-external'
    assert observed == ['one', 'two', 'one', 'two']
    changed = deepcopy(assertions)
    changed['manual'][0]['job']['queued_at'] = 'Different time'
    with pytest.raises(ValueError, match='conflicts with signed external attribution'):
        retire._census(cfg, scope, sites, changed, dict(one=None, two=None), publishing=True)
