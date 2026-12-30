"""Retire a closed manual PBS cohort using original evidence and current account censuses."""
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import re
import stat
import time
from types import MappingProxyType

from ag import _autonomy_store as disk, approval, attempt, config
from ag import autonomy_submission as records, node_targeting, pbs, remote, status, study
from ag.budget import Diagnostic, Issue, Scope, diagnosing
from ag.transport import SSHTransport, require_ok


REGISTRY = 'pbs-retirements'
SCHEMA = 'ag-pbs-live-census-retirement/1'


def _require(condition, message, issue=Issue.RETIREMENT_RECEIPT_UNVERIFIED):
    if not condition:
        raise issue.mark(ValueError(message))


def _hex(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def _tree(path, reads, root=None):
    """Bind every directory entry to its kernel identity, including later additions."""
    root = path if root is None else root
    handle = disk.directory(path)
    try:
        reads.directory(path, handle)
        yield [str(path.relative_to(root)), *records._fingerprint(os.fstat(handle))]
        for name in sorted(os.listdir(handle)):
            child = path / name
            info = os.stat(name, dir_fd=handle, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                yield from _tree(child, reads, root)
            else:
                _require(stat.S_ISREG(info.st_mode), 'Retired study contains a link or special file')
                fingerprint = records._fingerprint(info)
                reads.remember(child, fingerprint, fingerprint)
                yield [str(child.relative_to(root)), *fingerprint]
    finally:
        os.close(handle)


def _directory_hash(path, reads, live, recorded_device):
    tree = list(_tree(path, reads))
    if recorded_device is not None:
        # The original seal authenticates the volume and root. Keep the
        # receipt's device number only for entries on that verified mount.
        for entry in tree:
            _require(entry[1] == live['study_device'], 'Retired study contains a different mounted volume')
            entry[1] = recorded_device
    return approval.digest(tree)


def _scope(path, live, originals, submitted, *, expected_directory=None, recorded_device=None):
    reads = records._CAPTURE_READS.get()
    bucket = Path.home() / '.config/ag/manual-writers' / live['study_key']
    writers = []
    with disk.manual_writers(live['study_key']) as store:
        reads.directory(bucket, store.fd)
        names = set(os.listdir(store.fd))
        expected = set()
        for source, (digest, _) in sorted(originals.items()):
            _require(source.parent == bucket and source.name.endswith('.claim.json'),
                     'Retirement requires an original manual writer cohort')
            relative = source.name.removesuffix('.claim.json')
            close = relative + '.complete.json'
            expected.update((source.name, close))
            claim_bytes = records._read_file(source)
            completed_bytes = records._read_file(bucket / close)
            completion = records._json(completed_bytes)
            _require(sha256(claim_bytes).hexdigest() == digest
                     and completion.get('writer_id') == relative
                     and completion.get('claim_sha256') == digest, 'Historical writer pair differs')
            writers.append(dict(id=relative, claim_sha256=digest,
                                complete_sha256=sha256(completed_bytes).hexdigest()))
        _require(writers and names == expected, 'Historical writer cohort is incomplete or has new records')

    fingerprint = _directory_hash(path, reads, live, recorded_device)
    if recorded_device is not None:
        live = dict(live, study_device=recorded_device)
    _require(expected_directory is None or fingerprint == expected_directory, 'Retired study directory changed')
    jobs = []
    for folder in sorted((path / 'attempts').iterdir()):
        if folder.name.startswith('.') and not folder.is_dir():
            continue  # Sequence files are included in the directory fingerprint.
        raw, m = records._manifest_bytes(folder)
        _, state, job = attempt.local_record(folder)
        if job is None:
            _require(state['state'] == 'prepared' and not os.path.lexists(folder / '.submit-claim'),
                     'Historical study has dispatch without an exact job binding')
            continue
        _require(folder.name in submitted and m.get('scheduler') == 'pbs'
                 and state['state'] in ('finished', 'fetched', 'cancelled', 'failed'),
                 'Historical study has an unproven or nonterminal dispatch')
        b = records._read_file(folder / 'submission.json')
        jobs.append(dict(attempt=folder.name, cluster=m['cluster'], job_id=pbs.full_job_id(job),
                         job_name=m['pbs_job_name'], manifest_sha256=sha256(raw).hexdigest(),
                         submission_sha256=sha256(b).hexdigest()))
    _require(jobs and {item['attempt'] for item in jobs} == submitted
             and len({(item['cluster'], item['job_id']) for item in jobs}) == len(jobs),
             'Historical dispatch list does not cover the original submissions exactly')
    return dict(study_path=str(path), identity=live, directory_sha256=fingerprint, writers=writers, jobs=jobs)


def _sites(cfg, scope, *, purpose='global_audit'):
    result = {}
    for item in scope['jobs']:
        name = item['cluster']
        selected = config.select_cluster(cfg, name)
        server = item['job_id'].partition('.')[2]
        _require(config.scheduler_kind(selected) == 'pbs' and pbs.ordinary_server_job(item['job_id'], server),
                 'Historical job has no exact PBS server binding')
        group = config.pbs_account_group(selected, purpose=purpose)
        allowed = group.servers
        _require(not allowed or allowed == {server}, 'Historical PBS server identity has changed')
        identity = dict(account_sha256=group.account_sha256, server=server,
                        ag_root=selected['remote']['ag_root'])
        _require(name not in result or result[name] == identity, 'Conflicting historical PBS account bindings')
        result[name] = identity
    return result


def _path(raw):
    _require(isinstance(raw, str) and raw, 'PBS path attribution is missing',
             Issue.EXTERNAL_ATTRIBUTION_UNVERIFIED)
    path = raw if raw.startswith('/') else raw.partition(':')[2]
    parsed = PurePosixPath(path)
    _require(parsed.is_absolute() and '..' not in parsed.parts, 'Ambiguous PBS path attribution',
             Issue.EXTERNAL_ATTRIBUTION_UNVERIFIED)
    return str(parsed)


def _projection(row):
    variables = re.findall(r'(?:^|,)PBS_O_WORKDIR=([^,]+)', row.get('Variable_List', ''))
    paths = {_path(raw) for raw in [*variables, row.get('init_work_dir')] if raw}
    _require(len(paths) == 1, 'PBS working-directory attribution is missing or conflicting',
             Issue.EXTERNAL_ATTRIBUTION_UNVERIFIED)
    return dict(job_id=row['job_id'], job_name=row.get('Job_Name'), workdir=paths.pop(),
                output=_path(row.get('Output_Path')), queued_at=row.get('qtime'))


def _ag_job(work, output, root, name):
    parts = work.relative_to(root).parts
    _require(len(parts) == 2 and output == work / 'job.pbs.out'
             and parts[1].startswith(parts[0] + '-')
             and name == 'ag' + sha256(parts[1].encode()).hexdigest()[:12],
             'Live PBS job has missing or conflicting ag attribution', Issue.EXTERNAL_ATTRIBUTION_UNVERIFIED)
    study.identifier(parts[0])
    study.identifier(parts[1])
    return parts


def _classify(own, site, scope, cluster, manual):
    ancestor = PurePosixPath(site['ag_root']) / Path(scope['study_path']).name
    old = [item for item in scope['jobs'] if item['cluster'] == cluster]
    active = []
    used = set()
    for row in sorted(own.values(), key=lambda item: item['job_id']):
        job = _projection(row)
        work, output = PurePosixPath(job['workdir']), PurePosixPath(job['output'])
        _require(not any(job['job_id'] == item['job_id'] or job['job_name'] == item['job_name'] for item in old)
                 and not any(ancestor.name in path.parts for path in (work, output)),
                 'Historical study still has a live PBS job or conflicting attribution', Issue.RETIREMENT_CONFLICT)
        binding = (cluster, job['job_id'])
        external = manual.get(binding)
        if external is not None:
            _require(job == external['job'], 'Live PBS job conflicts with signed external attribution',
                     Issue.RETIREMENT_CONFLICT)
            used.add(binding)
            active.append(dict(job, attribution='reviewed-external', source=external['source']))
            continue
        root = PurePosixPath(site['ag_root'])
        _require(work.is_relative_to(root), 'Live PBS job has no verified attribution',
                 Issue.EXTERNAL_ATTRIBUTION_UNVERIFIED)
        parts = _ag_job(work, output, root, job['job_name'])
        active.append(dict(job, attribution='ag', study=parts[0], attempt=parts[1]))
    return active, used


def _assertions(data, sites):
    records._fields(data, {'manual', 'departed'}, 'retirement census assertions')
    _require(all(isinstance(data[key], list) for key in data), 'Retirement assertions must be lists')
    manual, departed = {}, set()
    for entry in data['manual']:
        records._fields(entry, {'cluster', 'job', 'source'}, 'external PBS attribution')
        records._fields(entry['job'], {'job_id', 'job_name', 'workdir', 'output', 'queued_at'}, 'external PBS job')
        name, job = entry['cluster'], entry['job']
        _require(name in sites and pbs.ordinary_server_job(job['job_id'], sites[name]['server'])
                 and all(isinstance(value, str) and value.strip() for value in (*job.values(), entry['source']))
                 and (name, job['job_id']) not in manual, 'Invalid or duplicate external PBS attribution')
        manual[(name, job['job_id'])] = entry
    for entry in data['departed']:
        records._fields(entry, {'cluster', 'job_id'}, 'departed PBS job')
        name, job = entry['cluster'], entry['job_id']
        _require(name in sites and pbs.ordinary_server_job(job, sites[name]['server'])
                 and (name, job) not in departed and (name, job) not in manual, 'Invalid departed PBS job')
        departed.add((name, job))
    return manual, departed


def _check_server(transport, expected):
    response = transport.run(remote.pbs_evidence_server())
    if response.returncode == 255:
        require_ok(response, 'PBS server identity')
    _require(pbs.query_stderr_ok(response), 'PBS server identity is unavailable',
             Issue.SCHEDULER_ACCOUNT_UNVERIFIED)
    server = pbs.parse_evidence_server(response.stdout)
    _require(server['server'] == expected, 'Live PBS server differs from the historical job binding',
             Issue.SCHEDULER_ACCOUNT_UNVERIFIED)


def _observe(cfg, name, site, transport):
    selected = config.select_cluster(cfg, name)
    ssh = config.ssh_identity(selected)
    _require(ssh is not None and records.account_identity(selected) == site['account_sha256'],
             'Retirement PBS login-account identity changed', Issue.SCHEDULER_ACCOUNT_UNVERIFIED)
    _check_server(transport, site['server'])
    username, rows, _ = status.inventory(transport)
    _require(username == ssh[2], 'Retirement PBS login does not match the configured account',
             Issue.SCHEDULER_ACCOUNT_UNVERIFIED)
    response = transport.run(remote.pbs_own_jobs())
    if response.returncode == 255:
        require_ok(response, 'PBS login-account query')
    _require(pbs.query_stderr_ok(response), 'Full login-account PBS query failed',
             Issue.SCHEDULER_ACCOUNT_UNVERIFIED)
    own, _, _, _ = node_targeting._own_cores(response.stdout, rows, username, site['server'])
    return own


def _census(cfg, scope, sites, assertions, transports, *, publishing,
            check_resources=False, scopes=None):
    manual, departed = _assertions(assertions, sites)
    first, second, matched = {}, {}, set()
    for pool in (first, second) if publishing else (first,):
        for name, site in sorted(sites.items()):
            try:
                with diagnosing(Issue.SCHEDULER_ACCOUNT_UNVERIFIED, Scope.UNKNOWN):
                    own = _observe(cfg, name, site, transports[name])
                with diagnosing(Issue.EXTERNAL_ATTRIBUTION_UNVERIFIED, Scope.UNKNOWN):
                    pool[name], used = _classify(own, site, scope, name, manual)
                if check_resources:
                    for job in pool[name]:
                        row = own[job['job_id']]
                        job['allocation'] = {key: value for key, value in row.items()
                                             if key in ('job_state', 'Job_Owner', 'exec_host', 'queue')
                                             or key.startswith('Resource_List.')}
                _require(not any(cluster == name and job in own for cluster, job in departed),
                         'A departed job is present in the current account census', Issue.RETIREMENT_CONFLICT)
                matched.update(used)
            except (ValueError, OSError) as exc:
                diagnostic = getattr(exc, 'diagnostic', None)
                if isinstance(diagnostic, Diagnostic) and scopes is not None:
                    exc.diagnostic = Diagnostic(diagnostic.issue, scopes.get(name, Scope.UNMAPPED))
                raise
    if publishing:
        _require(first == second, 'Two full PBS account censuses disagree')
        _require(matched == set(manual), 'Reviewed external attribution has no exact live job')
    return first


def _departed_report(assertions):
    return [dict(item, observation='absent', historical_attribution='unknown')
            for item in assertions['departed']]


def _check_terminal(item, start, end):
    _require(isinstance(start, dict) and isinstance(end, dict)
             and start.get('PBS_JOBID') == end.get('PBS_JOBID') == item['job_id']
             and type(end.get('returncode')) is int and 0 <= end['returncode'] <= 255,
             'Missing or mismatched historical PBS terminal receipt')
    _require(approval.timestamp(start['started_at']) <= approval.timestamp(end['finished_at'])
             <= datetime.now(timezone.utc), 'Invalid historical PBS terminal receipt chronology')


def _terminal_evidence(cfg, scope, transports):
    path = Path(scope['study_path'])
    result = []
    for item in scope['jobs']:
        _, m = records._manifest_bytes(path / 'attempts' / item['attempt'])
        site = config.for_manifest(cfg, m)
        transport = transports[item['cluster']]
        start, end = [status.read_receipt(site, m, transport, filename, item['job_id'])
                      for filename in ('ag-start.json', 'ag-exit.json')]
        _check_terminal(item, start, end)
        result.append(dict(job=item, start=start, end=end))
    return result


def _transports(cfg, sites):
    return {name: SSHTransport(config.select_cluster(cfg, name), read_only=True) for name in sites}


def _load(key):
    path = Path.home() / '.config/ag' / REGISTRY / (key + '.json')
    raw = records._read_file(path)
    record = records._json(raw)
    records._fields(record, {'schema', 'proposal', 'proposal_sha256', 'sealed_at', 'quote'}, 'PBS retirement')
    proposal = record['proposal']
    records._fields(proposal, {'scope', 'sites', 'assertions', 'site_coverage', 'terminal'}, 'PBS retirement proposal')
    _require(record['schema'] == SCHEMA and raw == disk.encode(record)
             and record['proposal_sha256'] == approval.digest(proposal)
             and isinstance(record['quote'], str) and record['quote'].strip()
             and approval.timestamp(record['sealed_at']) <= datetime.now(timezone.utc)
             and proposal['scope']['identity']['study_key'] == key, 'PBS retirement evidence was changed')
    coverage = proposal['site_coverage']
    records._fields(coverage, {'mode', 'historical_dispatch', 'active', 'departed'}, 'retirement site coverage')
    _require(coverage['mode'] == 'live_census' and coverage['historical_dispatch'] == 'unknown'
             and set(coverage['active']) == set(proposal['sites'])
             and coverage['departed'] == _departed_report(proposal['assertions']),
             'Retirement site coverage is incomplete')
    _require([row['job'] for row in proposal['terminal']] == proposal['scope']['jobs'],
             'Sealed terminal receipts do not cover the historical job list')
    for row in proposal['terminal']:
        _check_terminal(row['job'], row['start'], row['end'])
    scope = proposal['scope']
    study_path = Path(scope['study_path'])
    identity = records.study_identity(study_path, apfs=True)
    original = scope['identity']
    digest = identity.get('apfs_directory_sha256')
    if identity != original:
        device = original['study_device']
        _require(digest is not None and type(device) is int and device != identity['study_device']
                 and dict(identity, study_device=device) == original,
                 'Retirement study directory identity changed')
    if digest is not None:
        with records._registry(REGISTRY) as registry:
            directory_identity = dict(identity)
            del directory_identity['apfs_directory_sha256']
            _require(records.sealed_writer_remount(registry, path.name, raw, study_path, directory_identity),
                     'Historical PBS retirement lost its original file binding')
    return record, raw


class Verifier:
    """Retirement only replaces the failed age check for an exact closed cohort."""
    def __init__(self, cfg, *, offline=False, live=None):
        self.cfg = cfg
        self.offline = offline
        self.live = live or {}
        self.checked = set()
        self.census_started = None
        self.consumed = False

    def matches_origin(self, key, digest):
        return self.live.get(key) == digest

    def require_original(self, key, digest):
        _require(self.offline or self.matches_origin(key, digest),
                 'Historical PBS retirement requires a fresh complete live census', Issue.CENSUS_STALE)

    def annotate_failure(self, error):
        # Final and cutover readers share the same single-use verifier and age
        # check. Only refine an existing refusal, never authorize or retry it.
        from ag.pbs_final_retirement import _fresh
        diagnostic = getattr(error, 'diagnostic', None)
        if (self.consumed and not self.offline and isinstance(diagnostic, Diagnostic)
                and diagnostic.issue == Issue.RETIREMENT_RECEIPT_UNVERIFIED):
            try:
                _fresh(self.census_started)
            except ValueError:
                error.diagnostic = Diagnostic(Issue.CENSUS_STALE, diagnostic.scope)

    @diagnosing(Issue.RETIREMENT_RECEIPT_UNVERIFIED, Scope.UNKNOWN)
    def __call__(self, path, identity, originals, submitted):
        key = identity['study_key']
        try:
            record, raw = _load(key)
        except FileNotFoundError as exc:
            raise ValueError('Historical PBS directory lacks a sealed retirement') from exc
        self.require_original(key, sha256(raw).hexdigest())
        saved = record['proposal']['scope']
        _require(Path(saved['study_path']) == path and records.study_identity(path, apfs=True) == identity,
                 'Retirement study directory identity changed')
        old_device = saved['identity']['study_device']
        recorded_device = old_device if old_device != identity['study_device'] else None
        scope = _scope(path, identity, originals, submitted,
                       expected_directory=saved['directory_sha256'], recorded_device=recorded_device)
        _require(saved == scope, 'Retired study or its writer evidence changed')
        _require(record['proposal']['sites'] == _sites(self.cfg, scope), 'Retirement PBS site bindings changed')
        if not isinstance(self, RoutineVerifier):
            self.checked.add(path.name)


@dataclass(frozen=True)
class RoutineCensus:
    """One reconciled qstat/qselect sample, acquired before taking the machine lock."""
    cfg: dict
    group: config.PBSAccountGroup
    own: dict
    started: float | None
    transport: object
    usage_only: bool = False  # Legacy accounting callers cannot supply a full admission result.


@dataclass(frozen=True)
class _Coverage:
    digest: str
    account: tuple
    sites: frozenset
    members: frozenset


class RoutineVerifier(Verifier):
    """Local provenance for all receipts, live absence only for the named account."""

    def __init__(self, sample, originals, covered):
        super().__init__(sample.cfg)
        self.group = self._bound_group = sample.group
        self.usage_only = sample.usage_only
        self.census_started = self._started = sample.started
        self.originals = MappingProxyType(originals)
        self.covered = MappingProxyType(covered)
        self.reads = None

    def consume(self, cfg, target, reads):
        _require(not self.consumed and self.cfg == cfg and reads is not None
                 and reads is records._CAPTURE_READS.get() and target and target == self.group.peers,
                 'PBS routine census requires its exact target account and a single read')
        self.consumed = True
        self.reads = reads
        self.verify()

    def verify(self):
        from ag.pbs_final_retirement import _fresh
        _require(self.consumed and not self.offline and not self.live and self.census_started == self._started
                 and self.group == self._bound_group,
                 'Routine PBS census changed during accounting', Issue.CENSUS_STALE)
        selected = config.select_cluster(self.cfg, self.group.target)
        _require(config.pbs_account_group(selected, purpose='routine_target') == self.group,
                 'Routine PBS account changed during accounting', Issue.ACCOUNT_IDENTITY_UNVERIFIED)
        _fresh(self._started)

    def matches_origin(self, key, digest):
        # A local digest authenticates directory provenance, never site coverage.
        return self.originals.get(key) == digest

    def require_original(self, key, digest):
        _require(self.consumed and self.reads is not None and self.reads is records._CAPTURE_READS.get()
                 and self.matches_origin(key, digest), 'Unverified local PBS retirement origin')

    def exclusions(self, group):
        """An unobserved site and unbound prepared Attempts go through ordinary accounting."""
        key = group['group']
        self.require_original(key, group['retirement_sha256'])
        coverage = self.covered.get(key)
        if coverage is None:
            return set()
        members = frozenset((job['cluster'], job['attempt'], job['binding']['job_id'], job['job_name'])
                            for job in group['jobs'] if job['cluster'] in coverage.sites)
        _require(coverage.digest == group['retirement_sha256'] and members == coverage.members
                 and coverage.sites == self.group.peers.intersection(group['sites'])
                 and all((job['binding']['account_sha256'], job['binding']['server']) == coverage.account
                         for job in group['jobs'] if job['cluster'] in coverage.sites),
                 'Final PBS retirement differs from the covered account members')
        return {aid for _, aid, _, _ in members}


def require_verifier(cfg, verifier, diagnostic, target):
    if target is None:
        valid = type(verifier) is Verifier and verifier.cfg == cfg and verifier.offline == diagnostic
    else:
        valid = (type(verifier) is RoutineVerifier and verifier.cfg == cfg and not diagnostic
                 and target and target == verifier.group.peers and verifier.consumed
                 and verifier.reads is records._CAPTURE_READS.get())
    _require(valid, 'Retirement requires the original census verifier for this scope')


def _routine_jobs(sample, retired, departed, studies):
    """Absence is account-wide. Preserve which historical entry raised a conflict."""
    ids = {item['job_id']: item['cluster'] for item in retired}
    ids.update(departed)
    names = {item['job_name']: item['cluster'] for item in retired}
    for job_id, row in sample.own.items():
        name = row.get('Job_Name')
        variables = re.findall(r'(?:^|,)PBS_O_WORKDIR=([^,]*)', row.get('Variable_List', ''))
        workdirs = {PurePosixPath(_path(raw)) for raw in variables}
        if row.get('init_work_dir'):
            workdirs.add(PurePosixPath(_path(row['init_work_dir'])))
        output = PurePosixPath(_path(row['Output_Path'])) if row.get('Output_Path') else None
        paths = workdirs | ({output} if output else set())
        conflict = ids.get(job_id) or names.get(name) or next(
            (studies[part] for path in paths for part in path.parts if part in studies), None)
        if conflict:
            scope = Scope.TARGET if conflict == sample.group.target else Scope.PEER
            raise Issue.RETIREMENT_CONFLICT.mark(
                ValueError('Historical study or a departed job is present in the shared PBS account'), scope)
        _require(len(workdirs) <= 1 and (not names or isinstance(name, str) and name.strip()),
                 'PBS working-directory or job identity is ambiguous', Issue.EXTERNAL_ATTRIBUTION_UNVERIFIED)
        if workdirs and not sample.usage_only:
            work = workdirs.pop()
            for root in sample.group.roots:
                if work.is_relative_to(root):
                    _ag_job(work, output, root, name)


def _routine_verifier(sample, keys):
    from ag.pbs_final_retirement import _fresh
    cfg, group = sample.cfg, sample.group
    _fresh(sample.started)
    selected = config.select_cluster(cfg, group.target)
    _require(group.peers and len(group.servers) == 1
             and config.pbs_account_group(selected, purpose='routine_target') == group,
             'Invalid routine PBS account scope', Issue.ACCOUNT_IDENTITY_UNVERIFIED)
    server, = group.servers
    account = group.account_sha256, server
    _require(all(job == row['job_id'] and pbs.ordinary_server_job(job, server)
                 for job, row in sample.own.items()), 'Routine PBS endpoint differs from the live inventory',
             Issue.SCHEDULER_ACCOUNT_UNVERIFIED)
    originals, covered = {}, {}
    retired, departed, studies = [], {}, {}
    for key in keys:
        record, raw = _load(key)
        proposal = record['proposal']
        scope = proposal['scope']
        sites = _sites(cfg, scope)
        _require(sites and sites == proposal['sites'], 'Retirement PBS site bindings changed')
        # No positive independence or inventory reuse without an exact endpoint.
        # An incomplete binding retains the strict census diagnostics and cannot grant admission.
        unbound = {name: site for name, site in sites.items()
                   if not site.get('account_sha256') or not site.get('server')}
        if unbound:
            scopes = {name: Scope.TARGET if name == group.target else
                      Scope.PEER if name in group.peers else Scope.OTHER for name in sites}
            _census(cfg, scope, unbound, proposal['assertions'], _transports(cfg, unbound),
                    publishing=False, scopes=scopes)
            raise ValueError('Incomplete historical PBS account binding')
        _, absent = _assertions(proposal['assertions'], sites)
        originals[key] = sha256(raw).hexdigest()
        matching = group.peers.intersection(sites)
        for name, site in sites.items():
            binding = site['account_sha256'], site['server']
            _require(binding == account if name in matching else binding[0] != account[0],
                     'Historical PBS endpoint differs from target group', Issue.SCHEDULER_ACCOUNT_UNVERIFIED)
        if not matching:
            continue
        jobs = [job for job in scope['jobs'] if job['cluster'] in matching]
        members = frozenset((j['cluster'], j['attempt'], j['job_id'], j['job_name']) for j in jobs)
        covered[key] = _Coverage(originals[key], account, matching, members)
        retired.extend(jobs)
        departed.update((job, name) for name, job in absent if name in matching)
        studies[Path(scope['study_path']).name] = group.target if group.target in matching else min(matching)
    if covered and not sample.own:
        _require(sample.transport is not None, 'Empty PBS inventory needs an endpoint observation',
                 Issue.SCHEDULER_ACCOUNT_UNVERIFIED)
        with diagnosing(Issue.SCHEDULER_ACCOUNT_UNVERIFIED):
            _check_server(sample.transport, server)
    with diagnosing(Issue.EXTERNAL_ATTRIBUTION_UNVERIFIED):
        _routine_jobs(sample, retired, departed, studies)
    _fresh(sample.started)
    return RoutineVerifier(sample, originals, covered)


@diagnosing(Issue.RETIREMENT_RECEIPT_UNVERIFIED, Scope.UNKNOWN)
def live_verifier(source, *, observed_account=None, scopes=None):
    try:
        return _live_verifier(source, observed_account=observed_account, scopes=scopes)
    except (KeyError, IndexError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError('Malformed PBS retirement evidence') from exc


def _live_verifier(source, *, observed_account, scopes):
    # Remote evidence is collected before the caller acquires the machine mutex.
    routine = isinstance(source, RoutineCensus)
    started = source.started if routine else time.monotonic()
    try:
        with records._registry(REGISTRY) as registry:
            names = sorted(os.listdir(registry.fd))
    except FileNotFoundError:
        names = []
    keys = [name.removesuffix('.json') for name in names]
    _require(all(name == key + '.json' and _hex(key) for name, key in zip(names, keys)),
             'Invalid PBS retirement registry entry')
    if routine:
        _require(source.group.peers and source.group.target in source.group.peers,
                 'Empty or mismatched routine target', Issue.ACCOUNT_IDENTITY_UNVERIFIED)
        if not keys and source.started is None:
            return None  # A local-only hold estimate requires no retirement exemption.
        if observed_account is not None:
            _require(observed_account == (source.group.account_sha256, *source.group.servers, source.own),
                     'Shared PBS observation differs from routine target')
        return _routine_verifier(source, keys)
    _require(observed_account is None, 'Global verification cannot use a routine inventory')
    cfg = source
    if scopes is None and 'clusters' not in cfg:
        scopes = {cfg.get('_cluster', 'default'): Scope.TARGET}
    verified = {}
    for key in keys:
        record, raw = _load(key)
        scope = record['proposal']['scope']
        sites = _sites(cfg, scope)
        _require(sites == record['proposal']['sites'], 'Retirement PBS site bindings changed')
        _census(cfg, scope, sites, record['proposal']['assertions'], _transports(cfg, sites),
                publishing=False, scopes=scopes)
        verified[key] = sha256(raw).hexdigest()
    if verified:
        verifier = Verifier(cfg, live=verified)
        verifier.census_started = started
        return verifier
    return None


def review(cfg, key, assertions, *, seal=None, quote=None):
    """Read-only preview, or publish the same exact reviewed evidence after fresh checks."""
    _require(_hex(key) and (seal is None) == (quote is None), 'Supply an exact writer group and a paired seal/quote')
    captured = None

    def candidate(path, identity, originals, submitted):
        nonlocal captured
        _require(identity['study_key'] == key, 'Historical writer group differs')
        captured = _scope(path, identity, originals, submitted)

    bucket = Path.home() / '.config/ag/manual-writers' / key
    with records._capture_reads() as reads:
        with disk.manual_writers(key) as writers:
            path = records._pbs_manual_study(writers, bucket, key, records._PbsDirectories(candidate),
                                             {}, diagnostic_only=True)
        _require(captured is not None, 'This group does not require retirement at the historical age check')
        sites = _sites(cfg, captured, purpose='publishing')
        transports = _transports(cfg, sites)
        terminals = _terminal_evidence(cfg, captured, transports)
        active = _census(cfg, captured, sites, assertions, transports, publishing=True)
        proposal = dict(scope=captured, sites=sites, assertions=assertions, terminal=terminals,
                        site_coverage=dict(mode='live_census', historical_dispatch='unknown', active=active,
                                           departed=_departed_report(assertions)))
        digest = approval.digest(proposal)
    if seal is None:
        return dict(proposal=proposal, proposal_sha256=digest, sealed=False)
    _require(seal == digest and isinstance(quote, str) and quote.strip(),
             'Reviewed retirement digest differs from fresh evidence')
    value = dict(schema=SCHEMA, proposal=proposal, proposal_sha256=digest, quote=quote,
                 sealed_at=datetime.now(timezone.utc).isoformat())
    with records.machine_lock(create=False):
        reads.verify()
        with records._registry(REGISTRY, create=True) as registry:
            records._publish_study_record(registry, key + '.json', disk.encode(value), path,
                                          records.study_identity(path))
    return dict(proposal_sha256=digest, sealed=True)
