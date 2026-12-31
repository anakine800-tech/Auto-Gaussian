"""Single-use submission. Ambiguous qsub outcomes stop the entire batch."""
from contextlib import contextmanager, nullcontext, ExitStack
from datetime import datetime, timezone
from pathlib import Path
import os
import tempfile
import time
import sys
from ag import node_targeting, approval, attempt, cards, confirm, journal, parent_chk, remote, state, status, slurm, submission, budget
from ag.config import (for_manifest, scheduler_kind, shared_clusters, committed_cap, shared_cap_summary,
                       optional_resource_caps, pending_account, validate_job_resources, validate_walltime)
from ag.budget import Diagnostic, Issue, Scope, diagnosing, propagate
from ag.transport import bound_transport
from ag.locks import claim, submission_lock
from ag.transport import require_ok, run_probes, TransportError, SSHConnectionError, error_class, redact_stderr


class UnknownSubmission(RuntimeError):
    pass


def failure_message(error):
    """Public receipt and failure note. Local audit exceptions can contain private evidence."""
    if isinstance(error, TransportError):
        return 'Submission transport failed; stop and inspect locally'
    if isinstance(error, UnknownSubmission):
        return str(error)  # Fixed recovery instruction, even when a pending write failed.
    diagnostic = getattr(error, 'diagnostic', None)
    if isinstance(diagnostic, Diagnostic):
        issue = diagnostic.issue
        if issue == Issue.PENDING_CORRUPT:
            return budget.PENDING_ERROR
        if issue == Issue.LEDGER_UNVERIFIED:
            return 'Cannot verify budget ledger; stop and reconcile with the owner'
        if issue == Issue.LOCAL_IO_FAILED:
            return 'Local submission evidence could not be read or saved'
        if issue == Issue.SCHEDULER_ACCOUNT_UNVERIFIED:
            return 'Complete scheduler login-account usage is unverified'
        if issue == Issue.SLURM_DENIED:
            return 'Target node is not allowed by Slurm denied_nodes'
        if issue == Issue.TARGET_UNVERIFIED:
            return 'Target node unavailable; stop'
        if issue in (Issue.QUOTA_EXCEEDED, Issue.HELD_QUOTA, Issue.JOB_LIMIT):
            return str(error)  # Constructed solely from fixed labels and validated core counts.
        return 'Shared-account local reservations could not be verified'
    if isinstance(error, (OSError, KeyError)):
        return 'Submission evidence unavailable; stop and inspect locally'
    return str(error)


class UserCancelled(ValueError):
    pass


class WaitingForRoute(ValueError):
    """No placement is available; this is not a new submission or failure."""
    pass


@contextmanager
def autonomous_transaction(cfg):
    """Fixed lock order, for local check/reserve/consume only."""
    from ag.autonomy_submission import machine_lock
    # Waiting on an existing manual submit must not hold the all-study mutex.
    # Manual writer completion takes the machine mutex after releasing this
    # config lock; autonomy begin/start/resume never take a config lock.
    with submission_lock(cfg):
        with machine_lock():
            yield


def _initialize_pending(pending, peers, *, root=None):
    """Only discover durable dispatch evidence at cutover, never writer history."""
    from ag import study
    cfg = pending.cfg
    root_id = root or pending.root
    root = Path(pending.roots[root_id])
    claims = budget.claim_paths(root)
    elsewhere = pending.foreign_bindings() if scheduler_kind(cfg) == 'pbs' else {}
    for name, peer in peers.items():
        peer = dict(peer, local=dict(cfg['local'], studies_root=str(root)))
        if scheduler_kind(peer) == 'slurm':
            try:
                # A missing ledger still needs the strict, status-only trace
                # check. With a ledger, unrelated unclaimed damage belongs
                # to explicit inventory. Always check orphaned claims.
                if budget.ledger_path(peer).exists():
                    ledger = pending.ledger(peer)
                    pending.ledgers.add(name)
                else:
                    ledger = budget.read(peer, full=True)
                for path in claims:
                    record = attempt.local_record(path, name, 'slurm')
                    if record is None:
                        continue
                    budget._require_covered(path, *record, ledger['attempts'])
                    m, _, job = record
                    if ledger['attempts'][path.name]['state'] == 'reserved':
                        pending.reservation(ledger, m)
                        pending.add(m, job_id=job, state='unknown', root=root_id)
            except TransportError:
                raise
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                error = ValueError(f'Cluster {name}: cannot read budget-{name}.json ({redact_stderr(exc, peer)})')
                issue = Issue.LOCAL_IO_FAILED if isinstance(exc, OSError) else Issue.LEDGER_UNVERIFIED
                scope = Scope.TARGET if name == cfg['_cluster'] else Scope.PEER
                raise issue.mark(propagate(error, exc), scope) from exc
        else:
            for path in claims:
                record = attempt.local_record(study.local_path(root, path), name, 'pbs')
                if record is None:
                    continue
                m, current, job = record
                if pending.key(m, root_id) in elsewhere:
                    continue
                if current['state'] in ('finished', 'fetched', 'cancelled', 'failed_presubmit'):
                    continue
                if current['state'] == 'interrupted':
                    from ag import autonomy_submission as records
                    if not os.path.lexists(path / 'submission-summary.json') and records._manual_terminal_accounting(path):
                        continue
                if current['state'] == 'prepared' and job is None:
                    raise budget.pending_error()
                pending.add(m, job_id=job, state='unknown', root=root_id)


def _check_attempts(cfg, paths):
    # Only check the current batch here. Pending dispatches are checked by
    # exact path, without discovering other writers via the global registry.
    for path in paths:
        if attempt.local_record(path, cfg['_cluster'], scheduler_kind(cfg)) is None:
            raise ValueError(f'Attempt {path.name}: local inventory cluster mismatch')


@diagnosing(Issue.SCHEDULER_ACCOUNT_UNVERIFIED)
def _pending_inventory(cfg, paths, transport):
    if scheduler_kind(cfg) == 'slurm':
        return status.inventory(transport, cfg, paths=paths)
    _check_attempts(cfg, paths)
    return status.inventory(transport)


def _projected_release(usage, pending, path, m, visible, *, autonomous):
    """Only the exact audited owner can consume an UNKNOWN projection."""
    from ag import autonomy_submission as records, route
    if usage is None:
        return False
    saved = next((item for item in usage['records'] if records._record_location(item['record']) == path), None)
    if saved is None:
        return autonomous and any(item['kind'] == 'manual_terminal_excluded'
            and item['attempt_id'] == path.name
            and item['study_key'] == records.study_identity(path.parent.parent)['study_key']
            and item['state'] == state.read(path)['state'] for item in usage['warnings'])
    name = m.get('cluster', 'default')
    record = saved['record']
    if (record['account_sha256'] != pending.account or record['bundle_sha256'] != m['bundle_sha256']
            or record['selection']['result']['recommendation']['cluster'] != name):
        raise ValueError('Finished reservation and core ledger identity differ')
    field = 'name' if m.get('scheduler') == 'slurm' else 'Job_Name'
    placements = route.retain_live_unknowns(usage['placements'], {name}, [job.get(field) for job in visible.values()])
    return any(item['record_sha256'] == saved['sha256'] and item['state'] == 'finished'
               and item['cluster'] == name and item['cores'] == m['cores']
               and ('unknown_release' in item or autonomous or item['job_id'] is not None)
               for item in placements)


def _unique_pending_name(sources, target, manifest):
    field = 'attempt_id' if manifest.get('scheduler') == 'slurm' else 'pbs_job_name'
    for source in sources:
        for key, row in source.entries.items():
            if key != target and budget.pending_record(source, key, row)[1][field] == manifest[field]:
                return False
    return True


@diagnosing(Issue.PENDING_CORRUPT)
def _pending_usage(cfg, jobs, username, *, preview=False, batch=(), pending=None, usage=None, exclude=None):
    """Project all registered configs, updating only the locked local account."""
    from ag import autonomy_submission as records
    if pending is None:
        pending = budget.Pending.open(cfg, initialize=_initialize_pending if preview else None, preview=preview)
    is_slurm = scheduler_kind(cfg) == 'slurm'
    visible = {}
    for job in jobs:
        if not is_slurm and job['Job_Owner'].partition('@')[0] != username:
            continue
        if job['job_id'] in visible:
            raise Issue.SCHEDULER_ACCOUNT_UNVERIFIED.mark(ValueError('Duplicate scheduler job identity'), Scope.TARGET)
        visible[job['job_id']] = job
    autonomous = usage is not None
    held = 0
    changed = False
    seen, matched = set(), set()
    sources = [pending, *pending.peers()]
    for source in sources:
        ledgers = {}
        local = source is pending
        for key, row in list(source.entries.items()):
            name, root = row['cluster'], row['root']
            scope = Scope.TARGET if local and name == cfg['_cluster'] else Scope.PEER
            path, m, current, bound = budget.pending_record(source, key, row)
            aid = m['attempt_id']
            if key in seen:
                raise budget.pending_error(scope)
            seen.add(key)
            if is_slurm:
                if name not in ledgers:
                    ledgers[name] = source.ledger(dict(source.cfg, _cluster=name))
                ledger = ledgers[name]
                reservation = ledger['attempts'].get(aid)
                if reservation and reservation['state'] != 'reserved':
                    budget.verify_terminal(source, key, path, m, current, bound, reservation)
                    if local:
                        pending.remove(m, bound, root=root)
                        changed = True
                    continue
                source.reservation(ledger, m, scope=scope)
            in_batch = local and root == pending.root and name == cfg['_cluster'] and aid in batch
            observed = visible.get(bound)
            interrupted = not is_slurm and current['state'] == 'interrupted'
            if observed is not None:
                if bound in matched:
                    raise Issue.RESERVATION_UNVERIFIED.mark(
                        ValueError('Multiple pending records bind the same scheduler job'), scope)
                matched.add(bound)
                if is_slurm:
                    matches = observed['name'] == aid and observed['cores'] == m['cores']
                else:
                    matches = observed.get('Job_Name') == m['pbs_job_name'] and (
                        observed['job_state'] == 'C' or status.occupied([observed], username) == m['cores'])
                if not matches:
                    if not is_slurm and in_batch and not interrupted and (
                            observed['job_state'] == 'C' or status.occupied([observed], username) >= m['cores']):
                        continue  # Count live, but never retire on a display-name guess.
                    raise Issue.RESERVATION_UNVERIFIED.mark(
                        ValueError(f'Attempt {aid}: scheduler/core reservation identity mismatch'), scope)
                if interrupted:
                    # A reversible state can run again. A retained C isn't live
                    # usage, nor is one observation a formal departure proof.
                    if observed['job_state'] != 'C':
                        continue
                else:
                    if local and records._read_file(path / '.submit-claim') == records._CLAIM:
                        pending.remove(m, bound, root=root, echo=True)
                        changed = True
                    continue
            if not is_slurm and bound and current['state'] in ('finished', 'fetched', 'cancelled'):
                if local:
                    pending.remove(m, bound, root=root)
                    changed = True
                continue
            if in_batch or (local and root == pending.root and name == cfg['_cluster'] and aid == exclude):
                continue
            if local and bound and not row['job_id']:
                row.update(job_id=bound, state='submitted')
                changed = True
            if bound and current.get('queue_handoff') == 'departed':
                with records._capture_reads():
                    current_state = records._load_state(path.parent.parent, {}, readonly=True)
                    if records.verified_departure(path, submission.qualified(m, bound), current_state,
                                                  account_sha256=source.account):
                        continue
            if current['state'] == 'unknown' or interrupted or autonomous:
                owner = Path.home() / '.config/ag/autonomy-reservations' / records._filename(path)
                if usage is None and os.path.lexists(owner):
                    usage = records.pending_projection(cfg)
                if _projected_release(usage, source, path, m, visible, autonomous=autonomous):
                    # A foreign manual root may be covered only by the witness.
                    # Its same-name job invalidates an unbound absence as well.
                    if bound is not None or _unique_pending_name(sources, key, m):
                        continue  # Never delete a reversible release.
            held += row['cores']
    if changed and not preview:
        pending.save()
    return held


@diagnosing(Issue.PENDING_CORRUPT)
def _dispatch_hold(cfg, m, username, jobs, *, submitted=None, batch=(), autonomous=False):
    from ag import autonomy_submission as records
    pending = budget.Pending.open(cfg)
    is_slurm = scheduler_kind(cfg) == 'slurm'
    running, queued = (slurm.core_breakdown(jobs, username) if is_slurm else status.core_breakdown(jobs, username))
    usage = records.pending_projection(cfg) if autonomous and is_slurm else None
    held = _pending_usage(cfg, jobs, username, pending=pending, preview=True, batch=batch, usage=usage)
    if submitted:
        visible = {j['job_id'] for j in jobs if j['Job_Owner'].partition('@')[0] == username}
        held += sum(cores for job, cores in submitted.items() if job not in visible)
    cap, queue_cap = pending.limits()
    _check_fresh_capacity(running + queued + held, queued + held, m['cores'], cap, queue_cap, ValueError, held=held)
    pending.add(m)
    if is_slurm:
        pending.reservation(pending.ledger(cfg), m)
        pending.ledgers.add(cfg['_cluster'])
    pending.save(dispatch=True)


@diagnosing(Issue.PENDING_CORRUPT)
def _dispatch_result(cfg, m, *, job=None, rejected=False):
    pending = budget.Pending.open(cfg)
    # A late reply can follow an independent exact status binding and
    # settlement while autonomous dispatch was outside the config lock.
    if job and pending.key(m) not in pending.entries:
        return
    row = pending.check(m)
    if rejected:
        pending.remove(m, None)
    else:
        if row['job_id'] is not None and job != row['job_id']:
            raise budget.pending_error()
        row.update(state='submitted' if job else 'unknown', job_id=job)
    pending.save()


@diagnosing(Issue.RESERVATION_UNVERIFIED, Scope.UNKNOWN)
def _autonomous_unobserved_cores(root_cfg, selected, jobs, *, exclude=None):
    """Project verified resource releases without forgiving any core-hour debt."""
    from ag import autonomy_submission
    with autonomous_transaction(root_cfg):
        usage = autonomy_submission.read_reservations(root_cfg)
        pending = budget.Pending.open(selected, initialize=_initialize_pending)
        return _pending_usage(selected, jobs, None, pending=pending, usage=usage, exclude=exclude)


def autonomy_context(value, study_id):
    from ag import study
    from ag.cancel import QueueSource
    if isinstance(value, dict) and value.get('reroute_source') is not None and not isinstance(value['reroute_source'], QueueSource):
        raise ValueError('需要你看，请在 Mac 上人工确认取消；自主改投及取消后继未启用')
    required = {'run_id', 'token', 'plan_sha256', 'policy_name', 'object_id', 'job_class'}
    if (not isinstance(value, dict) or not required <= set(value)
            or set(value) - required - {'failure_class', 'reroute_source'}):
        raise ValueError('Complete autonomous run, policy, plan and object context required')
    for key in ('run_id', 'policy_name', 'object_id'):
        study.identifier(value[key])
    if not isinstance(value['token'], str) or not value['token']:
        raise ValueError('Current lease token is required')
    if value['job_class'] not in ('main', 'small'):
        raise ValueError('Autonomous object class must be main or small')
    failure = value.get('failure_class')
    if failure is not None:
        study.identifier(failure)
    return dict(value,
                study_id=study_id, failure_class=failure)


def check_autonomous_retry(cfg, study_id, context):
    from ag import autonomy
    c = autonomy_context(context, study_id)
    with autonomous_transaction(cfg), autonomy.submission_guard(cfg, study_id, c['run_id'], c['token'],
                                                               plan_sha256=c['plan_sha256']) as guard:
        autonomy.check_presubmit_retry(guard.snapshot, c['object_id'])
    return c


def report_autonomous_transport(cfg, study_id, context, exc, *, attempt_id=None):
    from ag import autonomy
    c = autonomy_context(context, study_id)
    current = autonomy.status(cfg, study_id)['state']
    saved = current.get('submissions', {}).get(attempt_id)
    if saved is not None and saved['dispatch_started'] is not None:
        # Transient placement reads are consumed inside observe_placement.
        # Any other post-acceptance transport failure still requires review.
        autonomy.pause_if_current_owner(cfg, study_id, c['run_id'], c['token'],
                                         'Accepted job observation failed; review retained evidence')
        return
    result = autonomy.record_presubmit_failure(cfg, study_id, c['run_id'], c['token'],
        object_id=c['object_id'], attempt_id=attempt_id, plan_sha256=c['plan_sha256'], reason=failure_message(exc))
    if result:
        try:
            autonomy.check_presubmit_retry(result['state'], c['object_id'])
        except autonomy.ObjectRefused as limit:
            autonomy.object_refused(cfg, study_id, c['run_id'], c['token'], c['object_id'], str(limit))
        except autonomy.PresubmitDeferred:
            pass


def autonomous_configuration(cfg):
    """Reread the actual configured bytes; an in-memory rule is not authority."""
    from ag.config import load_config
    if '_config_path' not in cfg:
        raise ValueError('Autonomous actions require a persisted local configuration')
    current = load_config(cfg['_config_path'])
    if (current['_config_dir'] != cfg['_config_dir']
            or current['local']['studies_root'] != cfg['local']['studies_root']):
        raise ValueError('Autonomous configuration or study root changed')
    return current


def bound_policy(cfg, snapshot, context):
    from ag import autonomy, autonomy_policy, autonomy_submission, route, study
    policy = autonomy_policy.read_policy(cfg, context['policy_name'])
    plan = snapshot['plans'][snapshot['current_plan']]
    autonomy_policy.check_plan_bounds(policy, plan['body']['spec'])
    digest = autonomy_policy.check_binding(policy, study_id=context['study_id'],
        study_key=autonomy_submission.study_identity(study.locate(cfg, context['study_id']))['study_key'],
        round_id=snapshot['current_round'], plan_sha256=context['plan_sha256'],
        routing_sha256=route.ladder_config_identity(cfg),
        now=datetime.fromtimestamp(autonomy.now(), timezone.utc))
    return policy, digest


def match_selection(manifest, selection):
    from ag.autonomy import ObjectRefused
    choice = selection['result']['recommendation']
    if choice is None:
        raise WaitingForRoute('No currently eligible routing cell: ' + selection['result']['reason'])
    for key in ('cluster', 'tier', 'cores', 'mem_gb'):
        if manifest[key] != choice[key]:
            raise ObjectRefused('Frozen Attempt differs from selected routing resource: ' + key)
    target = manifest.get('node_target', {})
    if (target.get('name') != choice['target_node']
            or target.get('fraction') != choice.get('node_fraction')):
        raise ObjectRefused('Frozen Attempt differs from selected routing node/fraction')
    return choice


class AutonomousSubmission:
    """One Attempt's action boundaries; no cached value is an action permit."""

    def __init__(self, cfg, path, context, *, wait_reason='unknown'):
        self.cfg, self.path = cfg, path
        self.context = autonomy_context(context, path.parent.parent.name)
        self.queue_source = self.context.get('reroute_source')
        self.requested_failure_class = self.context['failure_class']
        self.remedy_source = None
        self.rule_sha256 = None
        self.reservation = None
        self.dispatch_started = False
        self.live = None
        self.prepared_remedy = None
        self.wait_reason = wait_reason
        self.authorized_at = None

    def guard(self):
        from ag import autonomy
        c = self.context
        return autonomy.submission_guard(self.cfg, c['study_id'], c['run_id'], c['token'],
                                         plan_sha256=c['plan_sha256'])

    def checked(self, guard, *, consumed=False):
        from ag import autonomy, autonomy_policy, autonomy_submission, route
        from ag.config import select_cluster
        cfg = autonomous_configuration(self.cfg)
        snapshot = guard.snapshot
        autonomy.check_presubmit_retry(snapshot, self.context['object_id'])
        policy, digest = bound_policy(cfg, snapshot, self.context)
        if self.rule_sha256 is not None and digest != self.rule_sha256:
            raise ValueError('Autonomous rule changed during this submission')
        self.rule_sha256 = digest
        verified = autonomy_policy.check_attempt(cfg, self.path, policy)
        manifest = attempt.read_manifest(self.path)
        if manifest['tier'] == 'custom' or manifest.get('node_target', {}).get('allow_queue'):
            raise ValueError('Custom resources and explicit queue requests require manual submission')
        guard.check_link(cfg, cluster=manifest['cluster'])
        snapshot = guard.snapshot
        excluded = self.path.name if consumed else None
        if 'reroute_source' in manifest:
            raise ValueError('需要你看，请在 Mac 上人工确认取消；自主改投及取消后继未启用')
        if self.queue_source is None:
            self.remedy_source = autonomy_submission.verify_remedy_evidence(cfg, snapshot, self.context['object_id'],
                self.prepared_remedy, exclude_attempt=excluded)
        else:
            guard.check_link(cfg, cluster=self.queue_source.selected['_cluster'])
            self.queue_source.verify(cfg, snapshot, self.context, digest, path=self.path, exclude=excluded)
            if autonomy_policy.reroute_limits(policy) != self.queue_source.limits:
                raise ValueError('Reroute rule changed before dispatch')
        actual_failure = self.remedy_source['failure_class'] if self.remedy_source else None
        if consumed and (self.remedy_source != self.reservation['record']['remedy_source']
                         or actual_failure != self.reservation['record']['failure_class']):
            raise ValueError('Frozen remedy evidence changed after reservation')
        if self.requested_failure_class is not None and self.requested_failure_class != actual_failure:
            raise autonomy.ObjectRefused('Claimed remedy class differs from verified failure evidence')
        self.context['failure_class'] = actual_failure
        selected = select_cluster(cfg, manifest['cluster'])
        peers = shared_clusters(selected)
        live_inventory = None
        if self.live is not None:
            username, jobs = self.live
            is_slurm = scheduler_kind(selected) == 'slurm'
            own_jobs = [job for job in jobs
                        if (job['owner'] if is_slurm else job['Job_Owner'].split('@')[0]) == username]
            observed = {job['job_id']: job for job in own_jobs}
            live_inventory = (peers, [row.get('name' if is_slurm else 'Job_Name') for row in own_jobs])
        selection = route.autonomous_selection(cfg, snapshot, self.context,
            template=manifest['template'], walltime=manifest['walltime'],
            requested_tier=manifest['tier'],
            parent_cluster=manifest.get('parent_chk', {}).get('cluster'),
            exclude_ownership=self.reservation['sha256'] if consumed else None, live_inventory=live_inventory)
        try:
            choice = match_selection(manifest, selection)
        except WaitingForRoute as exc:
            if consumed:
                raise autonomy.ObjectRefused('Routing placement is no longer eligible after reservation') from exc
            raise
        if consumed:
            original = self.reservation['record']['selection']['result']['recommendation']
            if choice.get('config_sha256') != original.get('config_sha256'):
                raise ValueError('Routing configuration changed after reservation')
            keys = ('cell_id', 'capacity_node', 'target_node', 'node_fraction',
                    'batch_input_sha256')
            # A first member has a newly timed input on each recheck; subsequent
            # members must continue to reference the exact first batch origin.
            keys = tuple(key for key in keys if key != 'batch_input_sha256')
            if any(choice.get(key) != original.get(key) for key in keys):
                raise autonomy.ObjectRefused('Routing position changed after reservation')
        records = [v for v in snapshot.get('submissions', {}).values()
                   if v['round_id'] == snapshot['current_round']]
        existing = snapshot.get('submissions', {}).get(self.path.name)
        if consumed:
            if (not existing or existing['ownership_sha256'] != self.reservation['sha256']
                    or existing['aborted_before_dispatch'] is not None
                    or existing['dispatch_started'] is not None):
                raise ValueError('Autonomous Attempt is not an undispatched owned reservation')
            records = [v for v in records if v['attempt_id'] != self.path.name]
        placements = selection['input']['placements']
        usage = route._ladder_usage(cfg, manifest['cluster'], selection['input']['snapshots'],
                                    placements, datetime.fromtimestamp(autonomy.now(), timezone.utc))
        if self.remedy_source and self.remedy_source['completion'].get('source') == 'verified-absence':
            source = next((p for p in placements if p['record_sha256'] == self.remedy_source['source_ownership_sha256']), None)
            if not source or 'unknown_release' not in source or source['state'] != 'finished':
                raise autonomy.ObjectRefused('The reconciled UNKNOWN is no longer released by the shared account')
        occupancy = [dict(clusters=list(peers),
            committed_cores=usage['committed'], queued_cores=usage['queued'],
            jobs=sum(p.get('run_id') is not None for p in usage['active']),
            requested_cores=manifest['cores'], requested_jobs=1)]
        account_job_cap = route.autonomous_account_job_cap(cfg, manifest['cluster'])
        if account_job_cap is not None and occupancy[0]['jobs'] + 1 > account_job_cap:
            error = autonomy.ObjectRefused if self.queue_source else ValueError
            raise _quota_error(error, 'Bound routing shared-account autonomous job limit exceeded')
        if self.live is not None:
            running, queued = (slurm.core_breakdown(jobs, username) if is_slurm
                               else status.core_breakdown(jobs, username))
            relevant = [p for p in placements if p['cluster'] in peers]
            for p in relevant:
                if p['job_id'] in observed:
                    row = observed[p['job_id']]
                    if row.get('name' if is_slurm else 'Job_Name') != p['scheduler_job_name']:
                        raise ValueError('Live scheduler job disagrees with immutable ownership')
            pending = [p for p in relevant if p['job_id'] not in observed
                       and (p['state'] != 'finished' or p in usage['active'] and 'unknown_release' in p)]
            held = sum(p['cores'] for p in pending)
            # Use both sources conservatively. A newer live inventory cannot
            # weaken a stricter policy cap merely because monitor lags behind.
            occupancy[0]['committed_cores'] = max(occupancy[0]['committed_cores'], running + queued + held)
            occupancy[0]['queued_cores'] = max(occupancy[0]['queued_cores'], queued + held)
            if any('live_conflicting_resolution' in p or 'unknown_release' in p for p in pending):
                queue_cap = optional_resource_caps(selected).get('max_queued_cores')
                if (running + queued + held + manifest['cores'] > committed_cap(selected)
                        or queue_cap is not None and queued + held + manifest['cores'] > queue_cap):
                    raise _quota_error(ValueError, 'Live account core limit exceeded with an unbound UNKNOWN reservation',
                                       held=True)
            if consumed and not self.queue_source:
                # A manual peer may dispatch during autonomous upload. Check
                # the freshly audited placements under the same config lock.
                _check_fresh_capacity(running + queued + held, queued + held, manifest['cores'],
                                      committed_cap(selected), optional_resource_caps(selected).get('max_queued_cores'),
                                      ValueError)
        if self.queue_source and self.live is not None:
            entry_cap = optional_resource_caps(selected).get('max_queued_cores')
            load = occupancy[0]
            if (load['committed_cores'] + manifest['cores'] > committed_cap(selected)
                    or entry_cap is not None and load['queued_cores'] + manifest['cores'] > entry_cap):
                raise _quota_error(autonomy.ObjectRefused, 'Queue handoff no longer fits the account')
        autonomy_policy.check_budget(policy, plan_spec=snapshot['plans'][snapshot['current_plan']]['body']['spec'],
            round_attempts=len(records), requested_attempts=1, occupancy=occupancy, queue_handoff=self.queue_source is not None)
        bound_policy(cfg, guard.snapshot, self.context)
        guard.check_current('submit')
        if not approval.timestamp(policy['set_at']).timestamp() <= autonomy.now() < approval.timestamp(policy['expires_at']).timestamp():
            raise ValueError('Autonomous rule expired during action-boundary verification')
        return cfg, policy, manifest, verified, selection

    def validate(self):
        self.refresh_remedy()
        with autonomous_transaction(self.cfg):
            with self.guard() as guard:
                self.checked(guard)

    def refresh_remedy(self):
        """Read/hash scientific sources before taking any submission mutex."""
        from ag import autonomy, autonomy_submission
        if self.queue_source is not None:
            return
        current = autonomy.status(self.cfg, self.context['study_id'])['state']
        options = {'exclude_attempt': self.path.name if self.reservation is not None else None}
        if self.prepared_remedy is None:
            self.prepared_remedy = autonomy_submission.prepare_remedy_evidence(self.cfg, current,
                self.context['object_id'], **options)
        else:
            self.prepared_remedy = autonomy_submission.refresh_remedy_evidence(self.cfg, current,
                self.context['object_id'], self.prepared_remedy, **options)

    def consume(self, summary, manifest):
        from ag import autonomy_submission
        self.refresh_remedy()
        with autonomous_transaction(self.cfg), self.guard() as guard:
            cfg, policy, current_manifest, verified, selection = self.checked(guard)
            if (current_manifest != manifest or verified['inputs'] != manifest['inputs']
                    or verified['bundle_sha256'] != manifest['bundle_sha256']):
                raise ValueError('Frozen submission bytes changed before consumption')
            c = self.context
            record = dict(round_id=guard.snapshot['current_round'], run_id=c['run_id'],
                object_id=c['object_id'], failure_class=c['failure_class'],
                remedy_source=self.remedy_source,
                max_attempts=policy['max_attempts'], plan_sha256=c['plan_sha256'],
                rule_sha256=self.rule_sha256, routing_sha256=policy['routing_sha256'],
                policy_name=c['policy_name'], quote=policy['quote'], summary=summary, selection=selection)
            selected = for_manifest(cfg, manifest)
            ledger = None
            if scheduler_kind(selected) == 'slurm':
                ledger = budget.Pending.open(selected).ledger(selected)
                budget.check(selected, budget.requested(manifest), ledger=ledger)
            evidence = autonomy_submission.read_reservations(cfg,
                states={str(self.path.parent.parent): guard.snapshot})
            saved = autonomy_submission.write_reservation(cfg, self.path, record,
                batch_inputs=evidence['batch_inputs'], verified_state=guard.snapshot,
                validate_consume=guard.validate_consume, prepared_remedy=self.prepared_remedy, queue_source=self.queue_source)
            self.reservation = saved
            claim(self.path / '.submit-claim')
            approval.archive(self.path, saved['authorization'], summary)
            guard.consume(saved['consume'])
            if ledger is not None:
                budget.reserve(selected, manifest, ledger)
            # Global audits read status together with its journal. Publish both
            # while the same machine transaction still owns the reservation.
            state.write(self.path, 'submitting')
            self.authorized_at = journal.now()
            return saved['authorization']

    def boundary(self, stage):
        if self.queue_source is not None and stage == 'dispatch':
            self.queue_source.refresh()
        self.refresh_remedy()
        with autonomous_transaction(self.cfg), self.guard() as guard:
            _, _, manifest, _, _ = self.checked(guard, consumed=True)
            if stage == 'dispatch':
                _record_dispatch_wait(self.path, manifest, self.wait_reason, self.authorized_at)
                # Linearization point: pause can run during the subsequent
                # remote call, but cannot undo an already started dispatch.
                selected = for_manifest(self.cfg, manifest)
                _dispatch_hold(selected, manifest, *self.live, autonomous=True)
                try:
                    guard.dispatch_started(self.path.name)
                except BaseException:
                    _dispatch_result(selected, manifest, rejected=True)
                    raise
                self.dispatch_started = True

    def failed(self, target, note, *, failure_kind='global'):
        from ag import autonomy
        if self.reservation is None:
            return
        c = self.context
        with autonomous_transaction(self.cfg):
            current = state.read(self.path)
            if current['state'] in ('submitting', 'unknown', 'failed_presubmit'):
                state.write(self.path, target, note=note, **(
                    {'unknown_outcome': 'unknown_pending_reconcile'} if failure_kind == 'unknown_pending_reconcile' else {}))
            else:
                # A separate current observer may already have reconciled a
                # delayed dispatch. Preserve its exact known-job progression.
                manifest = attempt.read_manifest(self.path)
                submission.verified_job(self.path, manifest, current)
            autonomy.boundary_failure(self.cfg, c['study_id'], self.path.name,
                self.reservation['sha256'], run_id=c['run_id'], token=c['token'],
                dispatched=self.dispatch_started, reason=target, failure_kind=failure_kind)
            if not self.dispatch_started:
                manifest = attempt.read_manifest(self.path)
                selected = for_manifest(self.cfg, manifest)
                if scheduler_kind(selected) == 'slurm':
                    ledger = budget.Pending.open(selected).ledger(selected)
                    budget.reject(selected, manifest, ledger)

    def observe_placement(self, cfg, manifest, job_id, transport):
        """Query outside locks; fence only the existing placement publication."""
        from ag import autonomy
        c = self.context

        autonomy.check(self.cfg, c['study_id'], c['run_id'], c['token'],
                       action='observe', plan_sha256=c['plan_sha256'])
        try:
            response = transport.run(remote.jobs(job_id))
            if response.returncode == 255 and (response.ssh_failure == 'mux' or
                    error_class(response.stderr, 'failed') in ('connection_timeout', 'connection_reset')):
                raise SSHConnectionError('Placement query connection interrupted')
            if response.returncode and status.scheduler_absent(response):
                observed = None
            else:
                jobs = status.parse_jobs(require_ok(response, 'target placement qstat'))
                if (len(jobs) != 1 or jobs[0]['job_id'] != job_id
                        or jobs[0].get('Job_Name') != manifest['pbs_job_name']):
                    raise ValueError('Target placement scheduler identity mismatch')
                observed = jobs[0]
        except (OSError, ValueError) as exc:
            transient = (isinstance(exc, (TimeoutError, ConnectionError, SSHConnectionError)) or
                         isinstance(exc, TransportError) and
                         error_class(str(exc), 'failed') in ('connection_timeout', 'connection_reset'))
            with self.publication():
                current = state.read(self.path)
                if submission.verified_job(self.path, manifest, current) != job_id:
                    raise ValueError('Accepted placement binding changed')
                # A concurrent exact status may already have verified a placement.
                if current.get('node_placement', {}).get('state') not in ('verified', 'mismatch'):
                    current = state.write(self.path, current['state'],
                        node_placement=dict(state='unverified', target=manifest['node_target']['name']),
                        note='Job accepted; placement unverified; check with status')
            if transient and current.get('node_placement', {}).get('state') != 'mismatch':
                return current
            raise
        with self.publication():
            return node_targeting.retain_placement(self.path, manifest, observed)

    def publication(self):
        """Fence local observations without extending ownership across IO."""
        from ag import autonomy
        c = self.context
        return autonomy.observation_publication_guard(self.cfg, c['study_id'], c['run_id'],
            c['token'], action='observe', plan_sha256=c['plan_sha256'])


def prepare_autonomous(cfg, *, study_name, context, options):
    """Prepare with current ownership and trusted selection, never a JSON receipt."""
    from ag import autonomy, autonomy_submission, route
    if (options.get('cores') is not None or options.get('mem_gb') is not None
            or options.get('allow_queue', False) is not False):
        raise autonomy.ObjectRefused('Custom resources and explicit queue requests require manual preparation')
    c = autonomy_context(context, study_name)
    parent_cluster = None
    if options.get('parent_chk'):
        parent_id = options['parent_chk'].split(':', 1)[0]
        parent_cluster = attempt.read_manifest(attempt.find(cfg, parent_id)).get('cluster', 'default')
    with autonomous_transaction(cfg), autonomy.submission_guard(cfg, study_name, c['run_id'], c['token'],
                                    plan_sha256=c['plan_sha256']) as guard:
        current = autonomous_configuration(cfg)
        autonomy.check_presubmit_retry(guard.snapshot, c['object_id'])
        policy, digest = bound_policy(current, guard.snapshot, c)
        if c.get('reroute_source') is not None:
            c['reroute_source'].verify(current, guard.snapshot, c, digest)
        guard.check_link(current)
        selection = route.autonomous_selection(current, guard.snapshot, c,
            template=options['template'], walltime=options['walltime'],
            requested_tier=options.get('tier'), parent_cluster=parent_cluster)
        choice = selection['result']['recommendation']
        if choice is None:
            if c.get('reroute_source') is not None:
                guard.check_current('reroute')
                journal.append(Path(current['local']['studies_root']) / study_name, 'reroute',
                               c['reroute_source'].path.name, 'deferred', selection['result']['reason'])
                raise WaitingForRoute('Queue reroute skipped: ' + selection['result']['reason'])
            evidence = autonomy_submission.read_reservations(current,
                states={str(Path(current['local']['studies_root']) / study_name): guard.snapshot})
            saved = autonomy_submission.write_waiting(current, study_name, selection,
                                                       batch_inputs=evidence['batch_inputs'])
            guard.waiting(c['object_id'], saved)
            raise WaitingForRoute('No currently eligible routing cell: ' + selection['result']['reason'])
        if options['template'] not in policy['templates'] or choice['cluster'] not in policy['clusters']:
            raise ValueError('Selected template/cluster is outside the confirmed policy')
        guard.check_link(current, cluster=choice['cluster'])
    # Parsing and CREST's fixed read-only install check run outside both local
    # mutexes. Publication recaptures authorization instead of reusing this read.
    values = dict(options, cluster=choice['cluster'], tier=choice['tier'],
                  target_node=choice['target_node'], node_fraction=choice.get('node_fraction'))

    publishing = False

    @contextmanager
    def publication():
        nonlocal publishing
        publishing = True
        with autonomous_transaction(cfg), autonomy.submission_guard(cfg, study_name, c['run_id'], c['token'],
                                        plan_sha256=c['plan_sha256']) as guard:
            fresh = autonomous_configuration(cfg)
            fresh_policy, fresh_digest = bound_policy(fresh, guard.snapshot, c)
            if fresh_digest != digest or fresh != current:
                raise ValueError('Configuration or rule changed during preparation')
            if c.get('reroute_source') is not None:
                c['reroute_source'].verify(fresh, guard.snapshot, c, fresh_digest)
            guard.check_link(fresh, cluster=choice['cluster'])
            selected = route.autonomous_selection(fresh, guard.snapshot, c,
                template=values['template'], walltime=values['walltime'],
                requested_tier=values['tier'], parent_cluster=parent_cluster)['result']['recommendation']
            keys = ('cell_id', 'cluster', 'tier', 'cores', 'mem_gb', 'capacity_node', 'target_node', 'node_fraction')
            if selected is None or any(selected.get(k) != choice.get(k) for k in keys):
                if c.get('reroute_source') is not None:
                    journal.append(Path(fresh['local']['studies_root']) / study_name, 'reroute',
                                   c['reroute_source'].path.name, 'deferred', 'Target changed before preparation')
                    raise WaitingForRoute('Reroute target changed before Attempt publication')
                raise autonomy.ObjectRefused('Routing selection changed before Attempt publication')
            consumed = [row for row in guard.snapshot.get('submissions', {}).values()
                        if row['round_id'] == guard.snapshot['current_round']]
            if len(consumed) * 10 >= fresh_policy['max_attempts'] * 9:
                guard.pause('Round Attempt consumption reached 90%')
                raise ValueError('Round Attempt budget reached 90%')
            bound_policy(fresh, guard.snapshot, c)
            guard.check_current('prepare')
            if not approval.timestamp(fresh_policy['set_at']).timestamp() <= autonomy.now() < approval.timestamp(fresh_policy['expires_at']).timestamp():
                raise ValueError('Autonomous rule expired during preparation-boundary verification')
            yield

    try:
        manifest = attempt._prepare(current, study_name=study_name, publication=publication, **values)
    except TransportError:
        raise
    except (ValueError, OSError) as exc:
        # Once publication starts, failures can involve the shared sequence,
        # the lease, or a partly written bundle. Preserve the global stop.
        if publishing:
            raise
        raise autonomy.ObjectRefused(f'Object preparation failed: {exc}') from exc
    # Verify the actual frozen bytes, rather than a model's method declaration.
    from ag.autonomy_policy import check_attempt
    check_attempt(current, attempt.find(current, manifest['attempt_id']), policy)
    return manifest


def metadata(transport, cfg, manifest, name, *, checkpoint=False):
    command = remote.parent_chk_metadata if checkpoint else remote.metadata
    text = require_ok(transport.run(command(cfg, manifest, name)), 'remote file verification')
    expected_name = remote.attempt_dir(cfg, manifest) + '/' + remote.filename(name)
    return _file_metadata(text, expected_name)


def _file_metadata(text, expected_name):
    lines = text.splitlines()
    if len(lines) != 2 or not lines[0].isdigit():
        raise ValueError('Invalid remote file metadata')
    digest, _, reported_name = lines[1].partition('  ')
    if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest) or reported_name != expected_name:
        raise ValueError('Invalid remote hash response')
    return int(lines[0]), digest


def _verify_uploads(cfg, manifest, sections):
    staging = remote.upload_dir(cfg, manifest)
    for index, record in enumerate(manifest['inputs']):
        payload = require_ok(sections[f'file_{index}'], 'remote file verification')
        result = _file_metadata(payload, staging + '/' + record['name'])
        if result != (record['size'], record['sha256']):
            raise ValueError('Uploaded file hash mismatch; stop')


def capacity(cfg):
    """Admission counts all running and queued cores, independent of hardware."""
    return committed_cap(cfg)


def _pbs_confirmation_usage(cfg, jobs, username, running, queued, requested, cap, queue_cap, *,
                            shared_manual=False, account=None, pending_cores=None):
    """Describe the observed account and distinguish advisory from verified reserves."""
    own = [j for j in jobs if j['Job_Owner'].partition('@')[0] == username]
    active = {j['job_id']: j for j in own if j['job_state'] != 'C'}
    held = None
    ids = {j['job_id'] for j in own}
    proof = (account or {}).get('occupied_queue_account')
    verified = isinstance(proof, dict) and proof.get('source', 'full') == 'full'
    if verified:
        held = proof['queued'] - queued
    elif account is None and pending_cores is not None:
        held = pending_cores
    elif account is None and not shared_manual and sum(j['job_id'] in ids for j in jobs) == len(ids):
        try:
            held = node_targeting._unobserved_cores(
                cfg, active, username, None, [j.get('Job_Name') for j in own], preview=True)
        except TransportError:
            raise
        except (ValueError, OSError):
            pass  # An incomplete local audit can supply neither a zero hold nor a maximum.
    observed = running + queued
    text = f'\n已观测本人作业 {observed} 核（运行 {running}、排队 {queued}）。'
    if held is None:
        text += f'\n未回显预留尚待核验。本次申请 {requested} 核，按可见作业与本次申请小计 {observed + requested}'
    else:
        text += (f'\n本机核算的未回显预留 {held} 核，本次申请 {requested} 核。'
                 f'\n按已观测作业、未回显预留与本次申请小计 {observed + held + requested}')
    text += f' / 上限 {cap} 核。'
    if not verified:
        text += '完整账号占用尚待核验。'
    if queue_cap is not None:
        text += '\n按已知证据，排队及本次申请'
        if held is not None:
            text += '（含未回显预留）'
        text += f'小计 {queued + (held or 0) + requested} / 排队上限 {queue_cap} 核。'
    return text


def _fresh_target_check(cfg, manifest, transport, username, *, claimed, queue_handoff=False, manual=False,
                        sections=None, census_started=None):
    from ag.monitor import MonitorGenerationChanged, check_admission_generations

    def check(observation):
        nonlocal username
        with check_admission_generations():
            result = node_targeting.fresh_check(cfg, manifest, transport, username, claimed, manual=manual,
                                                sections=observation, census_started=census_started)
            if result is not None:
                username = result[0]
            return result

    phase = 'after upload, before qsub' if claimed else 'after confirmation'
    try:
        try:
            return check(sections)
        except MonitorGenerationChanged as first:
            # Includes the complete live PBS probes and a new local reservation
            # read. Upload metadata was verified before this call.
            try:
                return check(None)
            except MonitorGenerationChanged:
                raise Issue.EVIDENCE_CHANGED_CONCURRENTLY.mark(first, Scope.TARGET)
            except (ValueError, TransportError) as failure:
                raise failure from first
    except ValueError as exc:
        if queue_handoff and str(exc).startswith(('Target capacity changed', 'Target node unavailable:', 'PBS shared-account core limit',
                                                  'PBS shared-account queued core limit')):
            from ag.autonomy import ObjectRefused
            error = ObjectRefused
        else:
            error = ValueError
        wrapped = error(f'PBS target check {phase}: {exc}')
        raise Issue.TARGET_UNVERIFIED.mark(propagate(wrapped, exc), Scope.TARGET) from exc


def _quota_error(error, message, *, held=False):
    issue = Issue.HELD_QUOTA if held else Issue.QUOTA_EXCEEDED
    return issue.mark(error(message), Scope.TARGET)


def _check_fresh_capacity(used, queued, requested, cap, queue_cap, error, *, held=0):
    if used + requested > cap:
        raise _quota_error(error, 'Core limit changed during confirmation or upload; stop',
                           held=used - held + requested <= cap)
    if queue_cap is not None and queued + requested > queue_cap:
        raise _quota_error(error, 'Queued core limit changed during confirmation or upload; stop',
                           held=queued - held + requested <= queue_cap)


@diagnosing(Issue.SCHEDULER_ACCOUNT_UNVERIFIED)
def _pbs_batch_usage(jobs, username, submitted):
    running, queued = status.core_breakdown(jobs, username)
    visible = {job['job_id'] for job in jobs if job['Job_Owner'].partition('@')[0] == username}
    # PBS can acknowledge qsub before the job is in the account inventory.
    # Visible C jobs no longer need a hold.
    held = sum(cores for job_id, cores in submitted.items() if job_id not in visible)
    return running + queued + held, queued + held


def preflight(cfg, ids):
    """Reject changed hard limits before constructing or recording a transport."""
    if not ids or len(ids) != len(set(ids)):
        raise ValueError('Expected unique Attempt IDs')
    manifests = [attempt.read_manifest(attempt.find(cfg, id_)) for id_ in ids]
    if len({m.get('cluster', 'default') for m in manifests}) != 1:
        raise ValueError('Submit one cluster per confirmed batch')
    cfg = for_manifest(cfg, manifests[0])
    pending_account(cfg)
    if any('node_target' in m for m in manifests) and len(ids) != 1:
        raise ValueError('Submit exactly one targeted Attempt per confirmation')
    for m in manifests:
        with diagnosing(Issue.JOB_LIMIT):
            validate_job_resources(cfg, m['cores'], m['mem_gb'])
        with diagnosing(Issue.TARGET_UNVERIFIED):
            node_targeting.validate_binding(cfg, m)
        validate_walltime(cfg, m['walltime'])
    return cfg


def _record_dispatch_wait(path, manifest, reason, authorized_at):
    journal.append(path.parent.parent, 'submit_wait', path.name,
                   detail=dict(reason=reason, prepared_at=manifest.get('created_at'),
                               authorization_verified_at=authorized_at))


def submit(cfg, ids, transport, *, approval_id=None, policy_name=None, autonomous=None, wait_reason=None,
           json_output=False):
    from ag import autonomy, autonomy_submission
    if wait_reason is not None and not isinstance(wait_reason, str):
        raise ValueError('wait_reason must be text')
    wait_reason = (wait_reason or '').strip() or 'unknown'
    if autonomous is not None and (approval_id is not None or policy_name is not None):
        raise ValueError('Autonomous authorization cannot fall back to manual approval')
    if autonomous is not None:
        autonomous = dict(autonomous) if isinstance(autonomous, dict) else autonomous
        try:
            for id_ in ids:
                name = attempt.find(cfg, id_).parent.parent.name
                check_autonomous_retry(cfg, name, autonomous)
            return _submit(cfg, ids, transport, autonomous=autonomous, wait_reason=wait_reason, json_output=json_output)
        except (WaitingForRoute, autonomy.PresubmitDeferred):
            raise
        except autonomy.ObjectRefused as exc:
            for id_ in ids:
                name = attempt.find(cfg, id_).parent.parent.name
                from ag.cancel import QueueSource
                source = autonomous.get('reroute_source')
                if isinstance(source, QueueSource):
                    with autonomy.submission_guard(cfg, name, autonomous['run_id'], autonomous['token'],
                                                   plan_sha256=autonomous['plan_sha256']) as guard:
                        guard.check_current('reroute')
                        journal.append(source.path.parent.parent, 'reroute', source.path.name, 'deferred', failure_message(exc))
                else:
                    autonomy.object_refused(cfg, name, autonomous.get('run_id'), autonomous.get('token'),
                                            autonomous.get('object_id'), failure_message(exc))
            raise
        except TransportError as exc:
            for id_ in ids:
                name = attempt.find(cfg, id_).parent.parent.name
                report_autonomous_transport(cfg, name, autonomous, exc, attempt_id=id_)
            raise
        except UnknownSubmission:
            # The failure at the durable dispatch boundary already froze this object.
            raise
        except (ValueError, OSError):
            # A valid local journal can record the stop even if the lease/rule
            # has just expired. Damaged state remains untouched and blocking.
            for id_ in ids:
                name = attempt.find(cfg, id_).parent.parent.name
                autonomy.pause_if_current_owner(cfg, name, autonomous.get('run_id'), autonomous.get('token'),
                    'Autonomous submission stopped; review retained evidence')
            raise
    with ExitStack() as writers:
        names = sorted({attempt.find(cfg, id_).parent.parent.name for id_ in ids})
        for name in names:
            members = [id_ for id_ in ids if attempt.find(cfg, id_).parent.parent.name == name]
            writers.enter_context(autonomy.manual_write_guard(cfg, name, action='submit', attempt_ids=members))
        return _submit(cfg, ids, transport, approval_id=approval_id,
                       policy_name=policy_name, autonomous=autonomous, wait_reason=wait_reason, json_output=json_output)


def _submit(cfg, ids, transport, *, approval_id=None, policy_name=None, autonomous=None, wait_reason='unknown',
            json_output=False):
    root_cfg = cfg
    cfg = preflight(cfg, ids)
    transport = bound_transport(transport, cfg)
    is_slurm = scheduler_kind(cfg) == 'slurm'
    scheduler_command = 'sbatch' if is_slurm else 'qsub'
    if hasattr(transport, 'record_to'):
        # Autonomous status/journal publication belongs to the short local
        # transactions below, not a transport callback during network IO.
        transport.record_to([] if autonomous is not None else [attempt.find(cfg, id_) for id_ in ids])
    # Existing manual submission keeps its config budget mutex. Autonomous
    # submission takes it only in the short config -> machine transactions.
    configuration_lock = nullcontext() if autonomous is not None else submission_lock(cfg)
    with configuration_lock:
        prepared = []
        for id_ in ids:
            path = attempt.find(cfg, id_)
            m = attempt.read_manifest(path)
            if state.read(path)['state'] != 'prepared' or (path / '.submit-claim').exists():
                if autonomous is not None:
                    from ag.autonomy import ObjectRefused
                    raise ObjectRefused('Attempt already consumed or not prepared; submission refused locally')
                raise ValueError('Attempt already consumed or not prepared; submission refused locally')
            files = attempt.verified_files(cfg, path, m)
            prepared.append((path, m, files))
        # Batch confirmation is for a single template and scientific method/card.
        if len({(m['template'], m['science']['route'], m['science']['method_basis']) for _, m, _ in prepared}) != 1:
            raise ValueError('Batch requires the same template, route and method basis')
        autonomous_run = None
        if autonomous is not None:
            if len(prepared) != 1:
                raise ValueError('Each autonomous call binds exactly one object and Attempt')
            autonomous_run = AutonomousSubmission(root_cfg, prepared[0][0], autonomous, wait_reason=wait_reason)
            autonomous_run.validate()
            authorization = None
        else:
            authorization = approval.authorize(cfg, prepared, approval_id=approval_id, policy_name=policy_name)
        dialog = authorization is not None and authorization['method'] == 'dialog'
        compact_pbs = not is_slurm and autonomous_run is None and not dialog
        first_manifest = prepared[0][1]
        paths = [path for path, _, _ in prepared]
        target_probes = not is_slurm and ('node_target' in first_manifest or node_targeting.account_servers(cfg))
        with submission_lock(cfg) if autonomous_run else nullcontext():
            with diagnosing(Issue.PENDING_CORRUPT):
                pending = budget.Pending.open(cfg, initialize=_initialize_pending, preview=dialog)
            peers = shared_clusters(cfg)
            for name in pending.ledgers:
                if not budget.ledger_path(peers[name]).is_file():
                    scope = Scope.TARGET if name == cfg['_cluster'] else Scope.PEER
                    raise Issue.LEDGER_UNVERIFIED.mark(ValueError(budget.PENDING_ERROR), scope)
            budget_ledger = pending.ledger(cfg) if is_slurm else None
        account = None
        if compact_pbs and target_probes:
            _check_attempts(cfg, paths)
            username, jobs, account = _fresh_target_check(cfg, first_manifest, transport, None,
                                                           claimed=False, manual=True)
            used = status.occupied(jobs, username)
        else:
            username, jobs, used = _pending_inventory(cfg, paths, transport)
        if autonomous_run is not None:
            autonomous_run.live = (username, jobs)
        attachments = {}
        for path, m, _ in prepared:
            if 'parent_chk' in m:
                parent = parent_chk.resolve(cfg, m, jobs)
                observed = metadata(transport, cfg, parent, m['parent_chk']['source_name'], checkpoint=True)
                if m['template'] == 'formchk':
                    from ag.formchk import SHA_PARAMETER
                    if observed[1] != m['template_params'][SHA_PARAMETER]:
                        raise ValueError('FormChk source SHA-256 differs from the frozen checkpoint')
                attachments[path.name] = (parent, observed)
        with diagnosing(Issue.SCHEDULER_ACCOUNT_UNVERIFIED):
            running, queued = (slurm.core_breakdown(jobs, username) if is_slurm
                               else status.core_breakdown(jobs, username))
        # Named PBS accounts retain the full live proof (including cross-root
        # releases). Autonomous PBS placement accounting runs inside checked().
        full_pbs = not is_slurm and bool(node_targeting.account_servers(cfg))
        if autonomous_run is not None and is_slurm:
            held = _autonomous_unobserved_cores(root_cfg, cfg, jobs)
        elif dialog and full_pbs:
            # Advisory display only. Full account verification after the
            # click owns the cross-root refusal and its phase diagnostic.
            held = 0
        else:
            with submission_lock(cfg) if autonomous_run else nullcontext():
                held = _pending_usage(cfg, jobs, username, preview=dialog, pending=pending if dialog else None)
            if full_pbs or autonomous_run is not None:
                held = 0  # Do not add the same placements twice.
        observed_queued = queued
        used += held
        queued += held
        cap, queue_cap = pending.limits()
        limits = optional_resource_caps(cfg)
        requested = sum(m['cores'] for _, m, _ in prepared)
        from ag.autonomy import ObjectRefused
        queue_handoff = bool(autonomous_run and autonomous_run.queue_source)
        capacity_error = ObjectRefused if queue_handoff else ValueError
        proof = (account or {}).get('occupied_queue_account', {})
        committed_now = max(used, proof.get('committed', 0))
        queued_now = max(queued, proof.get('queued', 0))
        if committed_now + requested > cap:
            message = f'Core limit exceeded: {committed_now} occupied + {requested} requested / {cap} cap'
            raise _quota_error(capacity_error, message, held=running + observed_queued + requested <= cap)
        if queue_cap is not None and queued_now + requested > queue_cap:
            message = f'Queued core limit exceeded: {queued_now} queued + {requested} requested / {queue_cap} cap'
            raise _quota_error(capacity_error, message, held=observed_queued + requested <= queue_cap)
        if is_slurm:
            budget.check(cfg, sum(budget.requested(m) for _, m, _ in prepared), ledger=budget_ledger)
        budget_text = budget.summary(cfg, sum(budget.requested(m) for _, m, _ in prepared)) if is_slurm else None
        destination = f"Cluster: {cfg['_cluster']}\n"
        if 'display_name' in cfg:
            destination = f"Cluster: {cfg['display_name']}（{cfg['_cluster']}）\n"
        if is_slurm:
            destination += f"Partition: {cfg.get('partition', 'scheduler default')}\n"
        text = destination + '\n'.join(f"{m['attempt_id']} | {m['template']} | {m['tier']} {m['cores']} cores | "
                         f"{m['walltime']} | {cards.label(m)} | SHA256 {m['bundle_sha256'][:12]}" +
                         ('' if is_slurm else '\n' + attempt.cost_line(m)) for _, m, _ in prepared)
        shared_text = shared_cap_summary(cfg)
        if shared_text:
            text += '\n' + shared_text
        shared_manual = (autonomous_run is None and prepared[0][1].get('node_target', {}).get('name')
                         in node_targeting.manual_account_nodes(cfg))
        if shared_manual:
            text += '\nPBS 手动准入使用完整共享账号清单与本机预留。'
        manual_details = {}
        relaxed_details = []
        for path, m, files in prepared:
            text += '\n' + path.name + '\n' + attempt.resource_summary(cfg, m, include_references=False) + node_targeting.summary(m)
            relaxed = 'input_validation' in m
            if autonomous_run is None or relaxed:
                detail = attempt.summary(cfg, m, files=files, include_resource_references=False)
                if autonomous_run is None:
                    manual_details[path.name] = detail
                elif relaxed:
                    text += '\n' + detail
            if relaxed and autonomous_run is None:
                if dialog:
                    # Keep the exact advanced input visible for explicit
                    # confirmation, without archiving other members' bytes.
                    relaxed_details.append(manual_details[path.name])
                else:
                    skipped = ', '.join(m['input_validation']['skipped_checks'])
                    text += f'\n受控放宽输入，方法口径未核验。跳过检查：{skipped}'
            if path.name in attachments:
                text += '\n' + path.name + ' | ' + parent_chk.summary(m['parent_chk'], attachments[path.name][1])
        if target_probes:
            text += _pbs_confirmation_usage(cfg, jobs, username, running, queued, requested, cap, queue_cap,
                                            shared_manual=shared_manual, account=account,
                                            pending_cores=held if not full_pbs and not autonomous_run else None)
        else:
            text += (f'\n当前占用 {used} 核（运行 {running}、排队 {queued}；按集群上本人全部作业统计，含其他电脑和非 ag 提交的作业），'
                     f'\n提交后合计 {used + requested} / 上限 {cap} 核。'
                     f'\nag 不限制运行中的核数：集群空闲时，排队作业可能同时运行，最多 {used + requested} 核。')
        text += f'\n单作业上限 {cfg["resources"]["max_cores"]} 核。'
        if queue_cap is not None and not target_probes:
            text += f'\n当前排队 {queued} / 排队上限 {queue_cap} 核。'
            text += f'\n提交后排队及未观测预留最多 {queued + requested} / 排队上限 {queue_cap} 核（同集群入口共享）。'
        if 'scheduler_max_running_cores' in limits:
            text += (f'\n配置记录的调度器运行上限 {limits["scheduler_max_running_cores"]} 核；'
                     '由调度器执行，ag 未核实；必须由管理员实施，ag 未设置或验证该限制。')
        if budget_text:
            text += '\n' + budget_text
        prompt = '\n'.join([text, *relaxed_details])
        # A later check can still refuse. Keep identifying summaries off JSON stderr.
        if not json_output:
            print(prompt, file=sys.stderr, flush=True)
        if dialog and not confirm.confirm(prompt):
            for path, m, _ in prepared:
                journal.append(path.parent.parent, 'submit', path.name, 'user_cancelled')
            raise UserCancelled('Submission cancelled; Attempts remain prepared')
        if dialog:
            pending = budget.Pending.open(cfg, initialize=_initialize_pending)
            if is_slurm:
                budget_ledger = pending.ledger(cfg)
        if target_probes and not compact_pbs:
            # A dialog can stay open indefinitely. Recheck before consuming
            # authorization even though we displayed a live pre-dialog sample.
            for _, m, _ in prepared:
                _, _, checked = _fresh_target_check(cfg, m, transport, username, claimed=False,
                                                     queue_handoff=queue_handoff, manual=autonomous_run is None)
                if full_pbs and len(prepared) > 1:
                    # Reconcile the entire batch including local holds before consuming approval.
                    proof = checked['occupied_queue_account']
                    _check_fresh_capacity(proof['committed'], proof['queued'], requested, cap, queue_cap,
                                          capacity_error)
        # Recheck the entire batch after confirmation and the live probe. A
        # mismatch in any member stops before authorization or remote writes.
        for path, m, files in prepared:
            attempt.recheck_submission(cfg, path, m, files, after_dialog=dialog)
        range_approval = autonomous_run is None and approval.consume(cfg, prepared, authorization)
        results = []
        submitted = {}
        for path, m, files in prepared:
            names = tuple(record['name'] for record in m['inputs'])
            if autonomous_run is None:
                # Approval consumption or earlier batch members can take
                # time. Keep the resource and byte checks before each claim.
                attempt.recheck_submission(cfg, path, m, files)
                if range_approval:
                    approval.consume_range((path, m, files), authorization)
                claim(path / '.submit-claim')
            else:
                # Full per-Attempt science/resource/input summary is frozen
                # before the permanent claim and before any remote mutation.
                summary = attempt.summary(cfg, m, files=files, include_resource_references=False)
                authorization = autonomous_run.consume(summary + '\n\n' + text, m)
            authorized_at = journal.now()
            if is_slurm and autonomous_run is None:
                budget.reserve(cfg, m, budget_ledger)
            if autonomous_run is None:
                state.write(path, 'submitting')
            qsub_started = False
            binding_started = False
            rejection = None
            dispatch_held = False
            try:
                # Archive only claimed members; an interrupted batch must leave
                # later prepared members free to submit with fresh authorization.
                if autonomous_run is None:
                    approval.archive(path, authorization, text + '\n' + manual_details[path.name])
                # Other scheduler clients can submit during the confirmation window.
                if is_slurm:
                    with diagnosing(Issue.SCHEDULER_ACCOUNT_UNVERIFIED):
                        jobs = slurm.parse_queue(require_ok(transport.run(remote.slurm_jobs(user=username)), 'squeue'))
                        fresh_running, fresh_queued = slurm.core_breakdown(jobs, username)
                    fresh_used = fresh_running + fresh_queued
                    # The current Attempt has not reached dispatch yet.
                    fresh_held = (_autonomous_unobserved_cores(root_cfg, cfg, jobs, exclude=m['attempt_id'])
                                  if autonomous_run else _pending_usage(cfg, jobs, username))
                    fresh_used += fresh_held
                    fresh_queued += fresh_held
                    _check_fresh_capacity(fresh_used, fresh_queued, m['cores'], cap, queue_cap, capacity_error,
                                          held=fresh_held)
                elif not compact_pbs:
                    with diagnosing(Issue.SCHEDULER_ACCOUNT_UNVERIFIED):
                        jobs = status.parse_jobs(require_ok(transport.run(remote.jobs()), 'qstat'))
                        fresh_used, fresh_queued = _pbs_batch_usage(jobs, username, submitted)
                    if not full_pbs and not autonomous_run:
                        held = _pending_usage(cfg, jobs, username, batch={r['attempt_id'] for r in results})
                        fresh_used += held
                        fresh_queued += held
                    _check_fresh_capacity(fresh_used, fresh_queued, m['cores'], cap, queue_cap, capacity_error,
                                          held=held if not full_pbs and not autonomous_run else 0)
                if path.name in attachments:
                    parent, observed = attachments[path.name]
                    if parent_chk.resolve(cfg, m, jobs) != parent:
                        raise ValueError('Parent manifest changed during confirmation')
                if autonomous_run is not None:
                    autonomous_run.live = (username, jobs)
                    autonomous_run.boundary('create-directory')
                require_ok(transport.run(remote.create_attempt(cfg, m, uploaded=names)), 'new remote Attempt directory')
                if path.name in attachments:
                    attachment = m['parent_chk']
                    detail = dict(source_attempt=parent['attempt_id'], source_name=attachment['source_name'],
                                  target_attempt=m['attempt_id'], target_name='parent.chk',
                                  size=observed[0], sha256=observed[1])
                    with autonomous_run.publication() if autonomous_run is not None else nullcontext():
                        journal.append(path.parent.parent, 'copy_parent_chk', path.name, 'started', detail)
                    try:
                        if autonomous_run is not None:
                            autonomous_run.boundary('copy-parent-checkpoint')
                        require_ok(transport.run(remote.copy_parent_chk(cfg, parent, m)), 'parent chk copy')
                        source_result = metadata(transport, cfg, parent, attachment['source_name'], checkpoint=True)
                        target_result = metadata(transport, cfg, m, 'parent.chk', checkpoint=True)
                        if source_result != observed or target_result != observed:
                            raise ValueError('Parent chk hash/size changed after confirmation or copy; stop')
                    except BaseException:
                        with autonomous_run.publication() if autonomous_run is not None else nullcontext():
                            journal.append(path.parent.parent, 'copy_parent_chk', path.name, 'failed_presubmit', detail)
                        raise
                    with autonomous_run.publication() if autonomous_run is not None else nullcontext():
                        journal.append(path.parent.parent, 'copy_parent_chk', path.name, 'verified', detail)
                with tempfile.TemporaryDirectory(prefix='ag-submit-') as temp:
                    local = Path(temp)
                    for name, data in files.items():
                        with (local / name).open('xb') as handle:
                            handle.write(data)
                    if autonomous_run is not None:
                        autonomous_run.boundary('upload')
                    transport.upload(local, m, names)
                # Upload can take time: do not admit using the earlier observation.
                command = (node_targeting.live_probes(cfg, m, uploaded=names) if target_probes
                           else remote.upload_metadata(cfg, m, names))
                census_started = time.monotonic() if target_probes else None
                sections = run_probes(transport, command)
                _verify_uploads(cfg, m, sections)
                if target_probes:
                    live_user, live_jobs, _ = _fresh_target_check(cfg, m, transport, username, claimed=True,
                        queue_handoff=queue_handoff, manual=autonomous_run is None, sections=sections,
                        census_started=census_started)
                elif compact_pbs:
                    with diagnosing(Issue.SCHEDULER_ACCOUNT_UNVERIFIED):
                        live_user, live_jobs, _ = status.inventory(transport)
                        if live_user != username:
                            raise ValueError('PBS live login account changed')
                if target_probes or compact_pbs:
                    fresh_used, fresh_queued = _pbs_batch_usage(live_jobs, live_user, submitted)
                    with submission_lock(cfg) if autonomous_run else nullcontext():
                        held = _pending_usage(cfg, live_jobs, live_user, batch={r['attempt_id'] for r in results})
                    if not full_pbs and not autonomous_run:
                        fresh_used += held
                        fresh_queued += held
                    _check_fresh_capacity(fresh_used, fresh_queued, m['cores'], cap, queue_cap, capacity_error,
                                          held=held if not full_pbs and not autonomous_run else 0)
                    if compact_pbs and path.name in attachments:
                        if parent_chk.resolve(cfg, m, live_jobs) != parent:
                            raise ValueError('Parent manifest changed during upload')
                if is_slurm:
                    attempt.recheck_submission(cfg, path, m, files)
                dispatch = remote.slurm_submit if is_slurm else remote.submit
                dispatch_command = dispatch(cfg, m, uploaded=names)
                if autonomous_run is not None:
                    if target_probes:
                        _check_attempts(cfg, (path,))
                    else:
                        live_user, live_jobs, _ = _pending_inventory(cfg, (path,), transport)
                    autonomous_run.live = (live_user, live_jobs)
                    autonomous_run.boundary('dispatch')
                else:
                    _record_dispatch_wait(path, m, wait_reason, authorized_at)
                    if is_slurm:
                        _dispatch_hold(cfg, m, username, jobs)
                    else:
                        dispatch_jobs = live_jobs if target_probes or compact_pbs else jobs
                        _dispatch_hold(cfg, m, username, dispatch_jobs, submitted=submitted,
                                       batch={r['attempt_id'] for r in results})
                dispatch_held = True
                qsub_started = True
                result = transport.run(dispatch_command)
                if result.returncode:
                    if (autonomous_run is None and result.returncode == 73
                            and result.stdout == remote.UPLOAD_PUBLICATION_FAILED):
                        qsub_started = False
                        raise ValueError('Remote input publication failed before scheduler submission; stop')
                    if (autonomous_run is None and not is_slurm and result.returncode != 255
                            and result.stderr.lstrip().startswith('qsub:')):
                        qsub_started = False  # scheduler explicitly rejected the request
                        if 'node_target' in m:
                            rejection = dict(node=m['node_target']['name'], returncode=result.returncode,
                                             reason=('qsub: submission rejected' if json_output else
                                                     redact_stderr(result.stderr, cfg).strip()))
                        raise ValueError(f'{scheduler_command} explicitly rejected submission; do not resubmit this Attempt')
                    # A diagnostic prefix is not proof that the scheduler never
                    # accepted the request. Autonomous dispatch failures retain
                    # UNKNOWN; only the recorded pre-dispatch abort proves no
                    # submission. Keep the existing manual PBS behavior above.
                    raise UnknownSubmission(f'{scheduler_command} outcome unknown; stop and use read-only status')
                try:
                    job, reported_cluster = slurm.parse_submission(result.stdout) if is_slurm else (remote.job_id(result.stdout.strip()), None)
                    # A late exact response may bind an already dispatched job.
                    # Do not hold a study guard: authorization verification reads
                    # that same state, and does not authorize another action.
                    binding_started = True
                    with autonomous_transaction(root_cfg) if autonomous_run is not None else nullcontext():
                        submission.record(path, m, job, scheduler_cluster=reported_cluster,
                                          authorization=authorization)
                        _dispatch_result(cfg, m, job=job)
                        accepted = state.read(path)
                        if autonomous_run is None or accepted['state'] in ('submitting', 'unknown'):
                            accepted = state.write(path, 'submitted', job_id=submission.qualified(m, job))
                        else:
                            # Exact late binding is allowed; rewinding a newer
                            # observer's running/finished/fetched state is not.
                            submission.verified_job(path, m, accepted)
                except ValueError as exc:
                    error = UnknownSubmission(f'Unparseable {scheduler_command} response; stop and use read-only status')
                    raise propagate(error, exc) from exc
                results.append(dict(attempt_id=path.name, **accepted))
                if not is_slurm:
                    submitted[job] = m['cores']
            except BaseException as exc:
                if is_slurm and not qsub_started and autonomous_run is None:
                    budget.reject(cfg, m, budget_ledger)
                target = 'unknown' if qsub_started else 'failed_presubmit'
                note = (failure_message(exc) if isinstance(exc, (ValueError, TransportError, UnknownSubmission))
                        else 'Submission interrupted')
                if autonomous_run is not None:
                    from ag import autonomy
                    kind = ('global' if binding_started else 'unknown_pending_reconcile' if qsub_started else
                            'link' if isinstance(exc, autonomy.LinkDeferred) else
                            'ssh' if isinstance(exc, TransportError) else
                            'object' if isinstance(exc, (autonomy.ObjectRefused, autonomy.PresubmitDeferred)) else 'global')
                    autonomous_run.failed(target, note, failure_kind=kind)
                else:
                    fields = {'node_rejection': rejection} if rejection else {}
                    state.write(path, target, note=note, **fields)
                    if rejection:
                        journal.append(path.parent.parent, 'submit_rejection', path.name, target, rejection)
                if dispatch_held and not binding_started:
                    with submission_lock(cfg) if autonomous_run else nullcontext():
                        _dispatch_result(cfg, m, rejected=not qsub_started)
                if qsub_started:
                    error = UnknownSubmission(f'{scheduler_command} outcome unknown; no further remote writes')
                    raise propagate(error, exc) from exc
                raise
            if not is_slurm and 'node_target' in m:
                # Acceptance is already durably bound. A placement-query failure
                # must not turn a known job into an ambiguous qsub outcome.
                observed = (autonomous_run.observe_placement(cfg, m, job, transport)
                            if autonomous_run is not None else node_targeting.observe(cfg, path, m, job, transport))
                results[-1] = dict(attempt_id=path.name, **observed)
        return results
