"""Exact node binding, local candidates and live admission for named PBS jobs."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
import math
import re
import sys
import time
from string import Template

from ag import capacity, pbs, remote
from ag.budget import Issue, Scope, diagnosing, propagate
from ag.config import (RESOURCE_TIERS, committed_cap, optional_resource_caps, scheduler_kind,
                       select_cluster, shared_clusters)
from ag.transport import SSHTransport, TransportError, redact_stderr, require_ok, run_probes

# Append the whole node without changing existing option order or the default.
FRACTIONS = ('1/2', '1/4', '1')
_EMPTY_QUEUE_UNKNOWN = 'Site requires an empty node; target queue waiting requests could not be excluded'

# Reviewed T145 guard: exact nodefile names/count, before ANY executable body.
# A template update must be reviewed again before it can prove old placement.
_START_GUARD_SHA256 = '1cdbba1aa1fc942d7cd8ea7537f3b758c4af8001fad507d1e66792d1e79e5a4d'


def node_name(value):
    if (not isinstance(value, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,62}', value)
            or '..' in value or value.endswith('.')):
        raise ValueError('Invalid target node name')
    return value


def slurm_denied_nodes(cfg):
    entries = shared_clusters(cfg).values() if '_cluster_entries' in cfg else (cfg,)
    denied = set()
    for entry in entries:
        names = entry.get('denied_nodes', [])
        if not isinstance(names, list) or len({node_name(name) for name in names}) != len(names):
            raise ValueError('Slurm denied_nodes requires distinct exact node names')
        denied.update(names)
    return sorted(denied)


def validate_policy(cfg):
    if 'node_targeting' not in cfg:
        return
    p = cfg['node_targeting']
    if (scheduler_kind(cfg) != 'pbs' or not isinstance(p, dict)
            or set(p) - {'occupied_policy'} != {'allowed_nodes', 'denied_nodes', 'priority', 'restricted_nodes'}):
        raise ValueError('node_targeting requires PBS and explicit allow/deny/priority/restriction lists')
    for key in ('allowed_nodes', 'denied_nodes', 'restricted_nodes'):
        values = p[key]
        if not isinstance(values, list) or any(node_name(v) != v for v in values) or len(set(values)) != len(values):
            raise ValueError('Invalid node_targeting list')
    groups = p['priority']
    if not isinstance(groups, list) or not groups or any(not isinstance(g, list) or not g for g in groups):
        raise ValueError('node_targeting.priority requires ordered nonempty groups')
    flat = [node_name(n) for g in groups for n in g]
    if len(set(flat)) != len(flat) or set(flat) != set(p['allowed_nodes']):
        raise ValueError('Node priorities must cover the allowlist exactly once')
    if not set(p['restricted_nodes']) <= set(p['allowed_nodes']):
        raise ValueError('Restricted nodes must be in the allowlist')
    if 'occupied_policy' in p:
        site = p['occupied_policy']
        queue = cfg.get('queue') if cfg.get('scheduler') == 'pbs' else cfg['scheduler']['queue']
        optional = {'remaining_nodes', 'manual_account_nodes'}
        if (not isinstance(site, dict) or set(site) - optional != {'server', 'queue', 'queue_nodes', 'empty_only'}
                or not isinstance(site['server'], str)
                or not re.fullmatch(r'[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*', site['server'])
                or site['queue'] != queue):
            raise ValueError('Occupied-node policy must bind a PBS server and the configured queue')
        classified = set()
        for key in ('queue_nodes', 'empty_only', 'remaining_nodes'):
            names = site.get(key, [])
            if (not isinstance(names, list) or any(node_name(n) != n for n in names)
                    or len(names) != len(set(names)) or not set(names) <= set(p['allowed_nodes'])):
                raise ValueError('Invalid occupied-node policy list')
            if classified.intersection(names):
                raise ValueError('Conflicting occupied-node policy')
            classified.update(names)
        names = site.get('manual_account_nodes', [])
        eligible = set(site.get('remaining_nodes', [])) - set(p['denied_nodes']) - set(p['restricted_nodes'])
        if (not isinstance(names, list) or any(node_name(n) != n for n in names)
                or len(set(names)) != len(names) or not set(names) <= eligible):
            raise ValueError('Manual PBS account policy requires explicit remaining, non-denied nodes')


def manual_account_nodes(cfg):
    return cfg.get('node_targeting', {}).get('occupied_policy', {}).get('manual_account_nodes', [])


def with_manual_account_policy(cfg, cluster, policy):
    """Narrow one invocation while retaining the installed account and limits."""
    selected = select_cluster(cfg, cluster)
    targeting = selected.get('node_targeting', {})
    site = targeting.get('occupied_policy')
    if (site is None or not isinstance(policy, dict)
            or set(policy) != {'cluster', 'manual_account_nodes', 'denied_nodes'} or policy['cluster'] != cluster):
        raise ValueError('Manual PBS node policy must name the configured occupied PBS entry')
    denied, names = policy['denied_nodes'], policy['manual_account_nodes']
    if not isinstance(denied, list) or not isinstance(names, list) or not names:
        raise ValueError('Manual PBS node policy requires node lists and at least one manual node')
    denied = sorted(set(targeting['denied_nodes']).union(node_name(name) for name in denied))
    site = dict(site, manual_account_nodes=names)
    targeting = dict(targeting, denied_nodes=denied, occupied_policy=site)
    validate_policy(dict(selected, node_targeting=targeting))
    if 'clusters' not in cfg:
        return dict(cfg, node_targeting=targeting)
    entries = dict(cfg['clusters'])
    entries[cluster] = dict(entries[cluster], node_targeting=targeting)
    return dict(cfg, clusters=entries)


def _pbs_denied_nodes(cfg):
    peers = shared_clusters(cfg).values() if '_cluster_entries' in cfg else ()
    return list(dict.fromkeys(name for entry in (cfg, *peers)
                              for name in entry.get('node_targeting', {}).get('denied_nodes', [])))


def allowed(cfg, name, *, require_policy=True):
    node_name(name)
    validate_policy(cfg)
    p = cfg.get('node_targeting')
    if name in _pbs_denied_nodes(cfg) or (p is None and require_policy) or (p is not None and name not in p['allowed_nodes']):
        raise ValueError('Target node is not allowed')
    if p is not None and name in p['restricted_nodes']:
        raise ValueError('Target node has an unverified special CPU restriction')


def fraction_cores(slots, fraction='1/2'):
    if fraction not in FRACTIONS or type(slots) is not int or slots < 1:
        raise ValueError('Invalid node capacity or fraction')
    divisor = int(fraction[-1])
    if slots % divisor or slots < divisor:
        raise ValueError('Node slots do not divide exactly by the selected fraction')
    return slots // divisor


def options(cfg, slots):
    result = []
    resources = cfg['resources']
    for fraction in FRACTIONS:
        try:
            cores = fraction_cores(slots, fraction)
        except ValueError:
            continue
        # Frontend target discovery uses the legacy 2 GiB/CPU options.
        # The CLI binds the actual request directly, independent of this view.
        display = dict(cores=cores, mem_gb=cores * 2)
        tier = next((t for t in RESOURCE_TIERS if resources['tiers'].get(t) == display), None)
        if cores > resources['max_cores']:
            tier = None
        result.append(dict(fraction=fraction, **display, tier=tier))
    return result


def account_servers(cfg):
    """An opted-in entry requires the same owner proof on every peer entry."""
    if (not cfg or scheduler_kind(cfg) != 'pbs' or not any(
            'occupied_policy' in entry.get('node_targeting', {})
            for entry in [cfg, *cfg.get('_cluster_entries', {}).values()])):
        return set()
    return {p['server'] for entry in shared_clusters(cfg).values()
            if (p := entry.get('node_targeting', {}).get('occupied_policy'))}


def strict_nodes(text, jobs, queue_server=None, account_user=None):
    return pbs.parse_nodes(text, jobs, targeting=True, queue_server=queue_server, account_user=account_user)


def _own_cores(response, jobs, username, server):
    from ag.status import core_breakdown
    lines = response.splitlines()
    if (not isinstance(username, str) or len(lines) < 2
            or lines[0] != f'AG_OWNER {username}' or lines[-1] != 'AG_END'
            or not re.fullmatch(r'[A-Za-z0-9_.][A-Za-z0-9_.-]*', username)):
        raise ValueError('Incomplete PBS login-account job list or mismatched login')
    ids = lines[1:-1]
    if len(set(ids)) != len(ids) or any(not pbs.ordinary_server_job(job, server) for job in ids):
        raise ValueError('PBS login-account IDs are ambiguous, truncated or include an array')
    running, queued = core_breakdown(jobs, username)  # also validates owner/state and rejects own arrays
    detail_rows = [j for j in jobs if j['Job_Owner'].partition('@')[0] == username]
    details = {j['job_id']: j for j in detail_rows}
    if (len(details) != len(detail_rows) or any(not pbs.ordinary_server_job(job, server) for job in details)
            or any(j['job_id'] in details and j['Job_Owner'].partition('@')[0] != username for j in jobs)):
        raise ValueError('PBS login-account job identity is ambiguous')
    own = {job: row for job, row in details.items() if row['job_state'] != 'C'}
    if not own.keys() <= set(ids) <= details.keys():
        raise ValueError('PBS login-account job list differs from visible owner details')
    return own, running, queued, [row.get('Job_Name') for row in detail_rows]


def _check_own_allocations(jobs, username, rows):
    from ag.status import occupied
    for row in jobs:
        if row.get('Job_Owner', '').partition('@')[0] != username or row.get('job_state') == 'C':
            continue
        hosts = row.get('exec_host', '')
        if row['job_state'] not in ('R', 'E', 'S', 'Q', 'H', 'W', 'T'):
            raise ValueError('PBS login-account job state is ambiguous')
        if not hosts and row['job_state'] not in ('R', 'E', 'S'):
            continue
        slots = {}
        for host in hosts.split('+'):
            node, sep, part = host.partition('/')
            if not sep or not node:
                raise ValueError('PBS login-account allocation lacks exact execution slots')
            slots.setdefault(node, []).append(part)
        allocated = sum(pbs.slot_count(','.join(parts)) for parts in slots.values())
        if allocated != occupied([row], username):
            raise ValueError('PBS login-account requested cores and allocated slots disagree')
    if not rows or any(row.get('own_slots_consistent') is not True for row in rows):
        raise ValueError('PBS login-account node allocation could not be reconciled')


class _ReservationEvidenceError(ValueError):
    pass


class _RetirementEvidenceError(_ReservationEvidenceError):
    pass


def _reservation_diagnostic(cfg, error):
    # Only fixed labels reach the redactor. Raw failures may carry identifiers
    # that are outside the scope of SSH redaction.
    stage, reason = 'reservation_reconciliation', 'evidence_unverified'
    if isinstance(error, _RetirementEvidenceError):
        stage, reason = 'reservation_registry', 'retirement_unverified'
    elif isinstance(error, _ReservationEvidenceError):
        stage = 'reservation_registry'
        error = error.__cause__
        if str(error) == 'Original PBS directory evidence is missing or inconsistent':
            reason = 'original_directory_unverified'
        elif str(error).startswith('Manual writer'):
            reason = 'manual_writer_unverified'
    elif str(error) == 'Local and PBS login-account identities differ':
        stage, reason = 'account_identity', 'identity_unverified'
    if isinstance(error, OSError):
        reason = 'local_io_failed'
    return {key: redact_stderr(value, cfg) if 'ssh' in cfg else value
            for key, value in dict(stage=stage, reason=reason).items()}


@diagnosing(Issue.RESERVATION_UNVERIFIED, Scope.UNKNOWN)
def _unobserved_cores(cfg, own, username, claimed, live_names, *, census_started=None, transport=None,
                      shared_account=False, preview=False, usage_only=False):
    from ag import autonomy_submission as records, config, pbs_retirement, route, status
    identity = config.cached_ssh_identity(cfg)
    if identity is None or identity[2] != username:
        raise Issue.ACCOUNT_IDENTITY_UNVERIFIED.mark(
            ValueError('Local and PBS login-account identities differ'), Scope.TARGET)
    # The normal submission writer already has its configuration lock.
    # This short local scan must never hold the machine mutex across PBS I/O.
    source = (dict(clusters=cfg['_cluster_entries'], local=cfg['local'], _config_dir=cfg['_config_dir'])
              if '_cluster_entries' in cfg else cfg)
    peers = shared_clusters(cfg)
    if not peers:
        raise Issue.ACCOUNT_IDENTITY_UNVERIFIED.mark(ValueError('Empty PBS account target'))
    try:
        if preview:
            # A dialog has only qstat, no reconciled selector. Never request a
            # live retirement exemption or query a historical site for display.
            retirement = None
        else:
            group = config.pbs_account_group(cfg, purpose='routine_target', identity=identity)
            sample = pbs_retirement.RoutineCensus(source, group, own, census_started, transport, usage_only)
            observed = (group.account_sha256, *group.servers, own) if shared_account else None
            retirement = pbs_retirement.live_verifier(sample, observed_account=observed)
            if retirement is not None and (not isinstance(retirement, pbs_retirement.RoutineVerifier)
                                           or retirement.usage_only != usage_only or retirement.group != group):
                from ag.pbs_final_retirement import _fresh
                _fresh(retirement.census_started)
                raise ValueError('Expected a routine PBS account census')
    except TransportError:
        raise
    except (ValueError, OSError) as exc:
        error = _RetirementEvidenceError('PBS retirement evidence could not be verified')
        fallback = Issue.LOCAL_IO_FAILED if isinstance(exc, OSError) else Issue.RETIREMENT_RECEIPT_UNVERIFIED
        raise fallback.mark(propagate(error, exc)) from exc
    with records.machine_lock(create=False):
        options = {'retirement': retirement} if retirement is not None else {}
        if isinstance(retirement, pbs_retirement.RoutineVerifier):
            options['target'] = frozenset(peers)
        try:
            local = records.read_pbs_reservations(source, **options)['placements']
        except TransportError:
            raise
        except (ValueError, OSError) as exc:
            fallback = Issue.LOCAL_IO_FAILED if isinstance(exc, OSError) else Issue.RESERVATION_UNVERIFIED
            if isinstance(retirement, pbs_retirement.Verifier):
                retirement.annotate_failure(exc)
            # Local audit callers depend on this detail. The account observation
            # below exposes only a fixed refusal and the typed diagnostic.
            error = _ReservationEvidenceError(str(exc))
            raise fallback.mark(propagate(error, exc)) from exc
        held = 0
        mapped = []
        for item in local:
            if not item.get('unmapped_manual_account'):
                mapped.append(item)
            elif item['state'] != 'finished':
                # Historical manual manifests bind an entry label, not its SSH
                # account. Never release a hold on a same-number/name guess.
                if item['job_id'] is not None and item['job_id'] in own:
                    raise Issue.ACCOUNT_IDENTITY_UNVERIFIED.mark(
                        ValueError('Foreign manual reservation has an ambiguous PBS account binding'), Scope.UNMAPPED)
                held += item['cores']
        placements = route.pbs_placements(source, mapped, peers)
        for item in route.retain_live_unknowns(placements, peers, live_names):
            job = own.get(item['job_id'])
            if job is not None:
                if (job.get('Job_Name') != item['scheduler_job_name']
                        or status.occupied([job], username) != item['cores']):
                    raise ValueError('PBS job and local reservation identities disagree')
                continue
            if item['state'] == 'finished':
                continue
            if (claimed is not None and item['attempt_id'] == claimed['attempt_id']
                    and item['cluster'] == claimed['cluster'] and item['state'] == 'reserved'
                    and item['job_id'] is None):
                path = Path(cfg['local']['studies_root']) / claimed['study_id']
                if item['study_key'] == records.study_identity(path)['study_key']:
                    raw, frozen = records._manifest_bytes(path / 'attempts' / item['attempt_id'])
                    if frozen != claimed or item['manifest_sha256'] != sha256(raw).hexdigest():
                        raise ValueError('Current PBS reservation differs from the confirmed Attempt')
                    continue  # The caller adds its own already-claimed request once.
            held += item['cores']
        if isinstance(retirement, pbs_retirement.RoutineVerifier):
            from ag.pbs_final_retirement import _fresh
            _fresh(retirement.census_started)
    return held


def _account_result(rows, result, source):
    failed = 'occupied_queue_error' in result
    if failed and source == 'scheduler':
        result['occupied_queue_diagnostic'] = dict(stage='scheduler_account', reason='evidence_unverified')
    for row in rows:
        if failed:
            row.pop('occupied_queue_account', None)
            if source == 'scheduler':
                row['selectable'] = False
        row.update(result)
    return result


@dataclass
class _LiveAdmission:
    # Keep the cause and local contribution out of monitor rows and cached JSON.
    account_error: ValueError | None = None
    refusal: ValueError | None = None
    held: int = 0


def observe_occupied_account(cfg, rows, jobs, username, transport, claimed=None, *, shared_account=False,
                             response=None, source=None, live=None, census_started=None):
    """Monitor uses only its probe batch. Live and legacy callers also verify local holds."""
    if source not in (None, 'scheduler', 'full'):
        raise ValueError('Unknown PBS account source')
    servers = account_servers(cfg)
    if not servers:
        if username is None:
            return {}
        try:
            _check_own_allocations(jobs, username, rows)
            return {}
        except ValueError as exc:
            if live is not None:
                live.account_error = Issue.SCHEDULER_ACCOUNT_UNVERIFIED.mark(exc, Scope.TARGET)
            return _account_result(rows, dict(occupied_queue_error=str(exc)), source)
    if source != 'scheduler':
        # Only the full source can reach fresh_check. A legacy usage estimate
        # has no upstream sampling time and cannot authorize an action.
        if census_started is None:
            if source == 'full':
                raise Issue.CENSUS_STALE.mark(ValueError('Missing original PBS sample time'))
            census_started = time.monotonic()
        if response is None:
            response = transport.run(remote.pbs_own_jobs())
        if response.returncode == 255:
            require_ok(response, 'PBS login-account query')
    notice = False
    diagnostic = None
    try:
        if response is None or not pbs.query_stderr_ok(response):
            raise ValueError('PBS login-account query unavailable')
        if len(servers) != 1:
            raise ValueError('Conflicting PBS server identities for shared login account')
        server, = servers
        own, running, queued, live_names = _own_cores(response.stdout, jobs, username, server)
        notice = bool(response.stderr)
        _check_own_allocations(jobs, username, rows)
        proof = dict(server=server, committed=running + queued, queued=queued)
        if source != 'scheduler':
            try:
                held = _unobserved_cores(cfg, own, username, claimed, live_names,
                                         census_started=census_started, transport=transport,
                                         shared_account=shared_account, usage_only=source is None)
            except TransportError:
                raise
            except (ValueError, OSError) as exc:
                diagnostic = _reservation_diagnostic(cfg, exc)
                error = ValueError('Shared-account local reservations could not be verified')
                fallback = Issue.LOCAL_IO_FAILED if isinstance(exc, OSError) else Issue.RESERVATION_UNVERIFIED
                raise fallback.mark(propagate(error, exc)) from exc
            if live is not None:
                live.held = held
            proof['committed'] += held
            proof['queued'] += held
        if source is not None:
            proof['source'] = source
        result = dict(occupied_queue_account=proof)
    except ValueError as exc:
        if live is not None:
            live.account_error = Issue.SCHEDULER_ACCOUNT_UNVERIFIED.mark(exc, Scope.TARGET)
        result = dict(occupied_queue_error=str(exc))
        if diagnostic is not None:
            result['occupied_queue_diagnostic'] = diagnostic
    if notice:
        result['occupied_queue_notice'] = pbs.KEX_NOTICE_DETAIL
    return _account_result(rows, result, source)


def account_refusal(cfg, row, cores, *, live=None):
    def refuse(message, issue=Issue.SCHEDULER_ACCOUNT_UNVERIFIED):
        if live is not None:
            live.refusal = live.account_error or issue.mark(ValueError(message), Scope.TARGET)
        return message

    if row.get('occupied_queue_error'):
        return refuse(row['occupied_queue_error'])
    servers = account_servers(cfg)
    if not servers:
        return None
    proof = row.get('occupied_queue_account')
    if (not isinstance(proof, dict) or proof.get('source', 'full') not in ('scheduler', 'full')
            or servers != {proof.get('server')}
            or any(type(proof.get(k)) is not int or proof[k] < 0 for k in ('committed', 'queued'))
            or proof['queued'] > proof['committed']):
        return refuse('Complete PBS login-account usage is unverified')
    held = live.held if live is not None else 0
    if cores > cfg['resources']['max_cores']:
        return refuse('PBS shared-account core limit exceeded', Issue.JOB_LIMIT)
    limit = committed_cap(cfg)
    if proof['committed'] + cores > limit:
        issue = Issue.HELD_QUOTA if proof['committed'] - held + cores <= limit else Issue.QUOTA_EXCEEDED
        return refuse('PBS shared-account core limit exceeded', issue)
    cap = optional_resource_caps(cfg).get('max_queued_cores')
    if cap is not None and proof['queued'] + cores > cap:
        issue = Issue.HELD_QUOTA if proof['queued'] - held + cores <= cap else Issue.QUOTA_EXCEEDED
        return refuse('PBS shared-account queued core limit exceeded', issue)
    return None


def _evidence_reason(row):
    if row.get('targeting_issue') == 'unseen_node_jobs':
        return 'pbsnodes lists allocated jobs absent from qstat; their ownership is unknown'
    if row.get('targeting_issue') == 'ambiguous_jobs':
        return 'PBS job identity, owner or state is ambiguous'
    return 'Node and job evidence is missing or contradictory'


def idle(row):
    """Display observed occupation separately from eligibility to submit."""
    if row.get('targeting_issue') == 'unseen_node_jobs':
        return 'occupied', 'pbsnodes reports allocations whose job details are not visible'
    if (row.get('targeting_consistent') is not True or row.get('targeting_issue') is not None
            or any(type(row.get(k)) is not int or row[k] < 0 for k in ('cores_used', 'jobs'))
            or type(row.get('targeting_reserved')) is not bool):
        return 'unknown', _evidence_reason(row)
    if row.get('state') != 'free' or row.get('cores_used') != 0 or row.get('jobs') != 0 or row.get('targeting_reserved'):
        return 'occupied', 'Node has allocations, queued named requests, or is not free'
    if 'empty_only_waiters_checked' in row and row['empty_only_waiters_checked'] is None:
        return 'unknown', _EMPTY_QUEUE_UNKNOWN
    if row.get('mem_assigned_gb') not in (None, 0):
        return 'unknown', 'Assigned memory contradicts idle node evidence'
    total = row.get('mem_total_gb')
    if (type(row.get('cores_total')) is not int or row['cores_total'] < 1
            or type(total) not in (int, float) or not math.isfinite(total) or total <= 0):
        return 'unknown', 'Node capacity or memory is unknown'
    return 'available', 'Snapshot candidate only; explicit choice and fresh admission required'


def admission(row, cores, mem_gb, cfg=None, *, allow_queue=False, manual_node=False, live=None):
    """Apply the configured named-node rule using the original request size."""
    reason = None
    site = cfg.get('node_targeting', {}).get('occupied_policy', {}) if cfg else {}
    site_remaining = row.get('name') in site.get('remaining_nodes', [])
    remaining = manual_node or site_remaining
    assessment = capacity.evaluate_node(row, cores, mem_gb, scheduler='pbs', require_reported_slots=remaining)
    unseen = row.get('targeting_issue') == 'unseen_node_jobs'
    counts_valid = all(type(row.get(k)) is int and row[k] >= 0 for k in ('cores_used', 'jobs'))
    if cfg and row.get('name') in _pbs_denied_nodes(cfg):
        reason = 'Submission to this node is forbidden'
    elif not counts_valid or type(row.get('targeting_reserved')) is not bool:
        reason = _evidence_reason(row)
    elif remaining and (row['jobs'] > row['cores_used'] or (row['cores_used'] and not row['jobs'])):
        reason = 'PBS job count contradicts allocated CPU slots'
    elif (row.get('name') in site.get('empty_only', [])
          and (row.get('state') != 'free' or row['jobs'] or row['cores_used'] or row['targeting_reserved'])):
        reason = 'Site policy permits submission only to an empty node'
    elif unseen:
        if (row.get('targeting_consistent') is not False or row.get('capacity_cpu_consistent') is not True
                or not row['cores_used'] or not row['jobs']):
            reason = 'PBS allocation evidence is contradictory'
    elif row.get('targeting_consistent') is not True or row.get('targeting_issue') is not None:
        reason = _evidence_reason(row)
    elif (row['jobs'] or row['cores_used']) and 'targeting_issue' not in row:
        reason = 'Older snapshot lacks exact PBS job owner and slot checks'
    if not reason and unseen and not site_remaining and row.get('name') not in site.get('queue_nodes', []):
        reason = _evidence_reason(row) + '; site permission to queue on this occupied node is unverified'
    if not reason:
        reason = account_refusal(cfg, row, cores, live=live)
    if (not reason and row.get('name') in site.get('empty_only', [])
            and row.get('empty_only_waiters_checked') != site['queue']):
        reason = _EMPTY_QUEUE_UNKNOWN
    if reason:
        return dict(selectable=False, selectable_reason=reason, capacity=assessment)
    # Same supported PBS states as T156. Unknown availability alone cannot
    # distinguish an offline node from missing assigned-memory information.
    if row.get('state') not in ('free', 'job-busy', 'job-exclusive'):
        reason = 'Node state is unavailable or unsupported'
    elif remaining and row.get('capacity_cpu_consistent') is not True:
        reason = 'Remaining CPU slots cannot be verified'
    elif assessment['fits_total'] is not True:
        reason = '; '.join(assessment['reasons']) if remaining else 'Target capacity is unknown, inconsistent or insufficient'
    elif row['cores_used'] > row['cores_total']:
        reason = 'Node CPU allocation contradicts its total capacity'
    elif remaining and 'cores_available' not in assessment:
        reason = '; '.join(assessment['reasons'])
    elif remaining and not allow_queue and assessment['cores_available'] < cores:
        reason = f"Only {assessment['cores_available']} CPU slots remain on this node; request requires {cores}"
    else:
        assigned = row.get('mem_assigned_bytes')
        # Unknown assigned memory is advisory. Known contradictory allocation
        # must not become admissible merely because capacity returns unknown.
        if assigned is not None and (type(assigned) is not int or assigned < 0
                or assigned > row['mem_total_bytes']
                or (assigned > 0 and row['cores_used'] == 0 and row['jobs'] == 0)):
            reason = 'Assigned memory contradicts node allocation evidence'
        elif (row['cores_used'] == 0 and row['jobs'] == 0
              and row.get('mem_assigned_gb') not in (None, 0)):
            # Preserve the old idle-memory contradiction even when exact
            # assigned bytes are unavailable (e.g. fractional-byte requests).
            reason = 'Assigned memory contradicts node allocation evidence'
        elif remaining:
            # On an empty node no running allocation can contribute a lower
            # bound. Occupied snapshots must explicitly attest even a zero.
            known = assigned
            if known is None:
                known = row.get('mem_assigned_min_bytes', None if row['cores_used'] else 0)
            if known is None:
                reason = 'Occupied snapshot lacks the checked memory lower bound; refresh the monitor'
            elif type(known) is not int or not 0 <= known <= row['mem_total_bytes']:
                reason = 'Assigned memory contradicts node allocation evidence'
            elif not allow_queue and row['mem_total_bytes'] - known < mem_gb * 1024**3:
                reason = (f"Insufficient remaining memory on this node for the requested {mem_gb} GiB; "
                          f"at most {row['mem_total_bytes'] - known} bytes remain")
    eligible = ('Site permits queueing; login-account usage and reservations verified'
                if unseen else 'Total specs fit a named request; PBS decides queueing and placement')
    if allow_queue and not reason:
        eligible = 'Explicit queue request within total node capacity; PBS decides placement'
    elif remaining and not reason:
        memory = 'current available memory unknown' if row.get('mem_assigned_bytes') is None else 'remaining memory fits'
        eligible = f"Local policy allows request: {assessment['cores_available']} CPU slots remain; {memory}; PBS decides placement"
    return dict(selectable=reason is None,
                selectable_reason=reason or eligible,
                capacity=assessment)


def _cached_node_rows(cfg, cluster, now=None):
    from ag.route import _snapshot
    source_cfg = (dict(clusters=cfg['_cluster_entries'], local=cfg['local'], _config_dir=cfg['_config_dir'])
                  if '_cluster_entries' in cfg else cfg)
    snapshot = _snapshot(source_cfg, cluster, now or datetime.now(timezone.utc))
    data = snapshot['data']
    rows = []
    valid_until = None
    if snapshot['fresh']:
        observed = data['cluster']
        if not observed.get('nodes_error'):
            rows = observed.get('nodes', [])
        valid_until = (datetime.fromisoformat(snapshot['sampled_at'])
                       + timedelta(seconds=3 * data['interval_seconds'])).isoformat()
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        rows = []
    return rows, snapshot['sampled_at'], snapshot['fresh'], valid_until


def candidates(cfg, cluster='default', *, now=None, live=False):
    selected = select_cluster(cfg, cluster)
    if 'node_targeting' not in selected:
        reason = 'Node targeting is not enabled for this entry'
        if live:
            raise ValueError(reason)
        return dict(schema='ag-node-targets/1', cluster=cluster, fresh=False,
                    sampled_at=None, valid_until=None, nodes=[], status='disabled', reason=reason)
    validate_policy(selected)
    scoped_nodes = manual_account_nodes(selected)
    if live:
        from ag.config import ssh_identity
        if not scoped_nodes:
            raise ValueError('Live manual PBS discovery requires configured manual_account_nodes')
        identity = ssh_identity(selected)
        if identity is None:
            raise ValueError('Cannot identify local SSH scheduler account')
        transport = SSHTransport(selected, read_only=True)
        rows, _, _, _ = _live_account_rows(selected, transport, identity[2], shared_account=True)
        rows = [row for row in rows if row['name'] in scoped_nodes]
        sampled_at, fresh, valid_until = datetime.now(timezone.utc).isoformat(), True, None
    else:
        rows, sampled_at, fresh, valid_until = _cached_node_rows(cfg, cluster, now)
    policy = selected['node_targeting']
    groups = {n: i + 1 for i, group in enumerate(policy['priority']) for n in group}
    order = [n for g in policy['priority'] for n in g]
    denied = _pbs_denied_nodes(selected)
    order += [n for n in denied if n not in order]
    result = []
    for i, name in enumerate(order):
        matches = [r for r in rows if r.get('name') == name]
        row = matches[0] if len(matches) == 1 else {}
        opts = options(selected, row.get('cores_total'))
        if name in denied:
            status, reason = 'forbidden', 'Submission to this node is forbidden'
        elif name in policy['restricted_nodes']:
            status, reason = 'restricted', 'Special CPU mapping/allocation remains unverified'
        elif live and name not in scoped_nodes:
            status, reason = 'restricted', 'Node is outside the manual PBS account policy'
        elif not fresh:
            status, reason = 'stale', 'Monitor snapshot is unavailable, failed or stale'
        else:
            status, reason = idle(row)
            site = policy.get('occupied_policy', {})
            if (status == 'available' and name in site.get('empty_only', [])
                    and row.get('empty_only_waiters_checked') != site['queue']):
                status, reason = 'unknown', _EMPTY_QUEUE_UNKNOWN
        for o in opts:
            o.update(admission(row, o['cores'], o['mem_gb'], selected))
            # Keep the legacy display mapping. Exact/unknown capacity is
            # expressed by selectable, never relabelled as a missing tier.
            if row.get('mem_total_gb') is None or row['mem_total_gb'] < o['mem_gb']:
                o['tier'] = None
            if status in ('forbidden', 'restricted', 'stale'):
                o.update(selectable=False, selectable_reason=reason)
            elif o['tier'] is None and o['selectable']:
                o.update(selectable=False, selectable_reason='No configured tier fits this node and fraction')
        if status == 'available' and not any(o['tier'] for o in opts):
            status, reason = 'insufficient', 'No configured tier fits this node and fraction'
        selectable = any(o['selectable'] for o in opts)
        selectable_reason = next((o['selectable_reason'] for o in opts if o['selectable']),
                                 opts[0]['selectable_reason'] if opts else reason)
        candidate = dict(name=name, priority_group=groups.get(name), order=i + 1,
                         priority=i + 1, status=status, reason=reason, options=opts,
                         selectable=selectable, selectable_reason=selectable_reason)
        if 'occupied_queue_diagnostic' in row:
            candidate['occupied_queue_diagnostic'] = row['occupied_queue_diagnostic']
        result.append(candidate)
    result = dict(schema='ag-node-targets/1', cluster=cluster, fresh=fresh,
                  sampled_at=sampled_at, valid_until=valid_until, nodes=result,
                  status='ok' if fresh else 'cache_unavailable',
                  reason=None if fresh else 'Monitor snapshot is unavailable, failed or stale')
    if live:
        result['account_mode'] = 'shared-pbs'
    return result


def _check_queue_request(cfg, target, allow_queue):
    site = cfg.get('node_targeting', {}).get('occupied_policy', {})
    if allow_queue and target in site.get('empty_only', []):
        raise ValueError('Site policy permits submission only to an empty node')


def prepare(cfg, cluster, tier, resource, target, fraction, *, allow_queue=False, manual=False, transport=None):
    selected = select_cluster(cfg, cluster)
    if type(allow_queue) is not bool:
        raise ValueError('allow_queue must be an explicit boolean')
    if target is None:
        if 'node_targeting' in selected:
            raise ValueError('Explicit target node is required; no generic PBS fallback')
        if fraction is not None or allow_queue:
            raise ValueError('--node-fraction and --allow-queue require an explicit PBS target')
        return None

    is_pbs = scheduler_kind(selected) == 'pbs'
    binding = dict(name=target)
    if is_pbs:
        has_policy = 'node_targeting' in selected
        allowed(selected, target, require_policy=not manual)
        _check_queue_request(selected, target, allow_queue)
        if has_policy and fraction is None and tier != 'custom':
            fraction = '1/2'
    else:
        node_name(target)
        if target in slurm_denied_nodes(selected):
            raise ValueError('Target node is not allowed by Slurm denied_nodes')
        if fraction is not None or allow_queue:
            raise ValueError('--node-fraction and --allow-queue require a PBS target')

    if is_pbs and manual and target in manual_account_nodes(selected):
        # This site has a separate live discovery path. Only read hardware
        # specs here; qstat, qselect, quota and admission belong to submit.
        checker = transport if transport is not None else SSHTransport(selected, read_only=True)
        result = checker.run(remote.nodes())
        rows = pbs.parse_nodes(require_ok(result, 'target pbsnodes'), [])
        if not pbs.query_stderr_ok(result):
            raise ValueError('Unexpected diagnostics from PBS target query')
    else:
        rows, _, _, _ = _cached_node_rows(cfg, cluster)
    matches = [row for row in rows if row.get('name') == target]
    if len(matches) != 1 or matches[0].get('capacity_error'):
        raise ValueError('Target node is unavailable: missing or ambiguous static specifications')
    row = matches[0]
    slots = row.get('cores_total')
    if is_pbs:
        if row.get('state') not in ('free', 'job-busy', 'job-exclusive'):
            raise ValueError('Target node is unavailable: node state is unavailable or unsupported')
        total_memory = row.get('mem_total_bytes')
        if type(total_memory) is not int or total_memory < 1:
            raise ValueError('Target node total memory is unknown')
        fits_memory = resource['mem_gb'] * 1024**3 <= total_memory
    else:
        if (not selected.get('partition') or row.get('partition') != selected['partition']
                or row.get('partition_state') != 'up'):
            raise ValueError('Target Slurm node partition is unavailable or unverified')
        total_memory = row.get('mem_total_gb')
        if (type(total_memory) not in (int, float) or not math.isfinite(total_memory)
                or total_memory <= 0):
            raise ValueError('Target node total memory is unknown')
        fits_memory = resource['mem_gb'] <= total_memory
    if type(slots) is not int or slots < 1:
        raise ValueError('Target node total CPU slots are unknown')
    if fraction is not None and (resource['cores'] != fraction_cores(slots, fraction) or not fits_memory):
        raise ValueError('Selected tier must match target slots, fraction and memory')
    if resource['cores'] > slots or not fits_memory:
        raise ValueError('Target node has insufficient total CPU slots or memory')

    if is_pbs:
        binding.update(fraction=fraction, slots=slots, queue=selected['scheduler']['queue'])
        if allow_queue:
            binding['allow_queue'] = True
        if not has_policy:
            binding['manual_node'] = True
    return binding


def validate_binding(cfg, m):
    if 'node_target' not in m:
        if 'node_targeting' in cfg:
            raise ValueError('Explicit target node is required; no generic PBS fallback')
        return
    binding = m['node_target']
    if not isinstance(binding, dict):
        raise ValueError('Invalid immutable node binding')
    if scheduler_kind(cfg) == 'slurm':
        if set(binding) != {'name'}:
            raise ValueError('Invalid immutable Slurm node binding')
        if node_name(binding['name']) in slurm_denied_nodes(cfg):
            raise Issue.SLURM_DENIED.mark(ValueError('Target node is not allowed by Slurm denied_nodes'), Scope.TARGET)
        return
    if (set(binding) - {'allow_queue', 'manual_node'} != {'name', 'fraction', 'slots', 'queue'}
            or any(binding[key] is not True for key in ('allow_queue', 'manual_node') if key in binding)):
        raise ValueError('Invalid immutable PBS node binding')
    allowed(cfg, binding['name'], require_policy='manual_node' not in binding)
    _check_queue_request(cfg, binding['name'], binding.get('allow_queue', False))
    if binding['queue'] != cfg['scheduler']['queue']:
        raise ValueError('Target queue changed since preparation')
    slots, fraction = binding['slots'], binding['fraction']
    if (type(slots) is not int or slots < 1 or m['cores'] > slots
            or fraction is not None and m['cores'] != fraction_cores(slots, fraction)):
        raise ValueError('Bound node resources differ from the configured capacity')


def live_probes(cfg, manifest=None, *, uploaded=()):
    target = (manifest or {}).get('node_target', {}).get('name')
    site = cfg.get('node_targeting', {}).get('occupied_policy', {})
    return remote.pbs_target_probes(cfg, manifest, own=bool(account_servers(cfg)),
                                    queue=target in site.get('empty_only', []), uploaded=uploaded)


@diagnosing(Issue.SCHEDULER_ACCOUNT_UNVERIFIED)
def _live_account_rows(cfg, transport, username, *, claimed=None, shared_account=False, sections=None, live=None,
                       census_started=None):
    from ag.status import pbs_inventory
    servers = account_servers(cfg)
    if sections is None:
        census_started = time.monotonic()
        sections = run_probes(transport, live_probes(cfg))
    observed_user, jobs, _ = pbs_inventory(sections, jobs_operation='target qstat')
    if username is not None and observed_user != username:
        raise ValueError('PBS live login account changed')
    username = observed_user
    nodes_result = sections['nodes']
    text = require_ok(nodes_result, 'target pbsnodes')
    if not servers and 'queues' not in sections and not pbs.query_stderr_ok(nodes_result):
        raise ValueError('Unexpected diagnostics from PBS target query')
    with diagnosing(Issue.TARGET_UNVERIFIED):
        rows = strict_nodes(text, jobs, next(iter(servers), None), username)
    account = observe_occupied_account(cfg, rows, jobs, username, transport, claimed,
                                       shared_account=shared_account, source='full', response=sections.get('own_jobs'),
                                       live=live, census_started=census_started)
    proof = account.get('occupied_queue_account')
    if proof is not None and proof.get('source') != 'full':
        raise ValueError('PBS live check requires verified local reservations')
    if account.get('occupied_queue_notice'):
        print(account['occupied_queue_notice'], file=sys.stderr)
    return rows, account, jobs, username


@diagnosing(Issue.TARGET_UNVERIFIED)
def fresh_check(cfg, m, transport, username=None, claimed=False, *, manual=False, sections=None,
                census_started=None):
    validate_binding(cfg, m)
    if 'node_target' not in m and not account_servers(cfg):
        return
    if sections is None:
        census_started = time.monotonic()
        sections = run_probes(transport, live_probes(cfg, m))
    elif census_started is None and account_servers(cfg):
        if 'queues' in sections and not pbs.query_stderr_ok(sections['queues']):
            raise ValueError(_EMPTY_QUEUE_UNKNOWN)
        raise Issue.CENSUS_STALE.mark(ValueError('Missing original PBS sample time'))
    shared_account = manual and m.get('node_target', {}).get('name') in manual_account_nodes(cfg)
    live = _LiveAdmission()
    rows, account, jobs, username = _live_account_rows(cfg, transport, username, claimed=m if claimed else None,
                                                      shared_account=shared_account, sections=sections, live=live,
                                                      census_started=census_started)
    if 'node_target' not in m:
        if account_refusal(cfg, account, m['cores'], live=live):
            raise live.refusal
        return username, jobs, account
    matches = [r for r in rows if r['name'] == m['node_target']['name']]
    if len(matches) != 1:
        raise ValueError('Target node missing or ambiguous')
    row = matches[0]
    if row['cores_total'] != m['node_target']['slots']:
        raise ValueError('Target capacity changed or insufficient; stop')
    site = cfg.get('node_targeting', {}).get('occupied_policy', {})
    if row['name'] in site.get('empty_only', []):
        from ag.monitor import parse_queues
        result = sections['queues']
        queues = parse_queues(require_ok(result, 'target qstat queues'),
                              include_total=True, include_waiting=True)
        queue_ok = pbs.query_stderr_ok(result)
        pbs.observe_empty_queue(site, [row], queues if queue_ok else [], jobs)
        if queue_ok and result.stderr and not account.get('occupied_queue_notice'):
            print(pbs.KEX_NOTICE_DETAIL, file=sys.stderr)
    target = m['node_target']
    manual_node = target.get('manual_node') or target['fraction'] is None
    decision = admission(row, m['cores'], m['mem_gb'], cfg, allow_queue=target.get('allow_queue', False),
                         manual_node=manual_node and row['name'] not in site.get('queue_nodes', []), live=live)
    if not decision['selectable']:
        error = ValueError('Target node unavailable: ' + decision['selectable_reason'] + '; stop')
        raise propagate(error, live.refusal) from live.refusal
    return username, jobs, account


def placement(m, job):
    """Exact identities only: no hostname-prefix or short/FQDN guessing."""
    b = m['node_target']
    hosts = job.get('exec_host', '') if job else ''
    evidence = dict(target=b['name'], exec_host=hosts, state='pending')
    if job is None or job.get('job_state') in ('Q', 'H', 'W', 'T'):
        return evidence
    # An allocated exec_host on a queued job is not evidence of execution.
    if job.get('job_state') not in ('R', 'E', 'S', 'C') or not hosts:
        evidence['state'] = 'unverified'
        return evidence
    count, names, slots_by_node = 0, set(), {}
    try:
        for host in hosts.split('+'):
            n, sep, slots = host.partition('/')
            if not sep:
                raise ValueError('Missing slot identity')
            names.add(node_name(n))
            slots_by_node.setdefault(n, []).append(slots)
        count = sum(pbs.slot_count(','.join(parts)) for parts in slots_by_node.values())
        evidence['state'] = 'verified' if names == {b['name']} and count == m['cores'] else 'mismatch'
    except ValueError:
        evidence['state'] = 'mismatch'
    return evidence


def summary(m):
    if 'node_target' not in m:
        return ''
    b = m['node_target']
    if m.get('scheduler') == 'slurm':
        return f"\nTarget node: {b['name']} | {m['cores']} cores / {m['mem_gb']} GB\n"
    fraction = f" | fraction {b['fraction']}" if b['fraction'] is not None else ''
    queue = ' | explicit queue request' if b.get('allow_queue') else ''
    return (f"\nTarget node: {b['name']}{fraction} | "
            f"{m['cores']} cores / {m['mem_gb']} GB | queue {b['queue']}{queue}\n")


@contextmanager
def start_placement(cfg, path, m, current, job, start):
    """Prove the *submitted bytes* executed a known guard before their receipt.

    Full bundle/template equality alone is not an ordering proof. Require the
    pinned guard at the first executable byte of that very script as well.
    Large reads stay outside the publication lock; pinned sources are rechecked
    inside it. The receipt has already passed status.read_receipt validation.
    """
    retained = (current.get('node_placement', {}).get('state') == 'verified'
                and (job is None or (job.get('job_state') == 'C' and not job.get('exec_host'))))
    if (start is None or retained
            or (job is not None and (job.get('exec_host')
                or job.get('job_state') not in ('R', 'E', 'S', 'C')))):
        yield None, lambda: None
        return
    from ag import attempt, render, submission
    from ag.facts import _publication_pin, _publication_unchanged
    with ExitStack() as handles:
        inputs = path / 'inputs'
        proofs = [_publication_pin(p, handles) for p in
                  (path.parent.parent, path.parent, path, path / 'manifest.json',
                   path / 'submission.json', path / 'status.json')]
        proofs.append(_publication_pin(inputs, handles, contents=True))
        proofs.extend(_publication_pin(p, handles) for p in inputs.iterdir())

        def verify():
            for proof in proofs:
                _publication_unchanged(proof)

        if (attempt.read_manifest(path) != m or 'cluster' not in m
                or not (path / 'submission.json').is_file()):
            raise ValueError('Start placement requires the unchanged submitted manifest and binding')
        job_id = submission.verified_job(path, m, current)
        if start.get('PBS_JOBID') != job_id:
            raise ValueError('Start placement receipt job identity mismatch')
        files = attempt.verified_files(cfg, path, m)
        script = files['job.pbs']
        guard = (render.TEMPLATES / 'node-target.pbs').read_bytes()
        if sha256(guard).hexdigest() != _START_GUARD_SHA256:
            raise ValueError('Unknown node start guard; placement cannot be proven')
        expected = Template(guard.decode()).substitute(
            target_node=m['node_target']['name'], cores=m['cores']).encode()
        # Only the reviewed shell and whole comment lines may precede the
        # guard. A copied guard in a later command, function or here-doc fails.
        shebang, newline, body = script.partition(b'\n')
        if shebang != b'#!/bin/sh' or not newline or b'\x00' in script:
            raise ValueError('Unrecognized node start script')
        while body.startswith(b'#'):
            _, newline, body = body.partition(b'\n')
            if not newline:
                break
        if not body.startswith(expected.partition(b'\n')[2]):
            raise ValueError('Known node start guard is not first in the submitted script')
        verify()
        yield dict(state='verified', source='node-guard+ag-start.json',
                   target=m['node_target']['name'], exec_host='',
                   job_id=submission.qualified(m, job_id), start_receipt=start,
                   script_sha256=sha256(script).hexdigest(),
                   bundle_sha256=m['bundle_sha256'], guard_sha256=_START_GUARD_SHA256), verify


def retain_placement(path, m, job, *, start_evidence=None):
    from ag import state
    current = state.read(path)
    evidence = placement(m, job)
    evidence['observed_at'] = datetime.now(timezone.utc).isoformat()
    # Never erase earlier verified execution identity after scheduler cleanup.
    previous = current.get('node_placement', {})
    if previous.get('state') == 'verified' and (job is None or (job.get('job_state') == 'C' and not job.get('exec_host'))):
        return current
    if start_evidence is not None and not (job or {}).get('exec_host'):
        evidence = dict(start_evidence, observed_at=evidence['observed_at'])
    result = state.write(path, current['state'], node_placement=evidence,
                         exit_status=current.get('exit_status'), note=current.get('note'))
    if evidence['state'] in ('mismatch', 'unverified'):
        raise ValueError('Target placement is not verified; stop automatic operations; do not cancel automatically')
    return result


def observe(cfg, path, m, job_id, transport):
    from ag import status, state
    try:
        result = transport.run(remote.jobs(job_id))
        if result.returncode and status.scheduler_absent(result):
            return retain_placement(path, m, None)
        jobs = status.parse_jobs(require_ok(result, 'target placement qstat'))
        if len(jobs) != 1 or jobs[0]['job_id'] != job_id or jobs[0].get('Job_Name') != m['pbs_job_name']:
            raise ValueError('Target placement scheduler identity mismatch')
    except (OSError, ValueError):
        current = state.read(path)
        state.write(path, current['state'], node_placement=dict(state='unverified', target=m['node_target']['name']),
                    note='Job accepted; placement query failed; stop')
        raise
    return retain_placement(path, m, jobs[0])
