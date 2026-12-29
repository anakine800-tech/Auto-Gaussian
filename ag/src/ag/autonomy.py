"""Autonomous-run bookkeeping and read-only reconciliation, separate from submission.

Journal replay prevents counter resets after crashes. A fresh lease token
fences a resumed old process; pause is serialized only with short local IO.
Reconciliation delegates scheduler reads to status. Consumers recheck the
lease before every publication and submission boundary.
"""
from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import UUID, uuid4

from ag import __version__, locks, study
from ag import _autonomy_store as disk

RUN_SECONDS = 60 * 60
LEASE_SECONDS = 90 * 60
COUNTERS = ('attempt', 'remedy', 'cancel', 'reroute')
ACTIONS = ('prepare', 'submit', 'remedy', 'cancel', 'reroute', 'observe', 'fetch', 'organize')
READ_ACTIONS = ('observe', 'fetch', 'organize')
SUBMISSION_FIELDS = {'attempt_id', 'object_id', 'failure_class', 'ownership_sha256',
                     'round_id', 'run_id', 'plan_sha256', 'rule_sha256', 'max_attempts'}


class _SubmissionLimit(ValueError):
    """A verified round cannot consume more submissions without human review."""


class PublicationRefused(ValueError):
    """An observation lost its verified owner before final local publication."""


class ObjectRefused(ValueError):
    """This object's evidence needs human review; unrelated branches may proceed."""


class PresubmitDeferred(ValueError):
    """A presubmit failure or unavailable route must wait without retrying work."""


class LinkDeferred(PresubmitDeferred):
    """Cache evidence blocks a route; after consumption this is a real presubmit failure."""


def now():
    return datetime.now(timezone.utc).timestamp()


def text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field} must be nonempty text')
    return value


def number(value):
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError('Invalid autonomy time or duration')
    return value


def versions():
    # Adapt facts.ag_provenance's checkout check, with optional index writes
    # disabled: the public check command must remain read-only.
    root = Path(__file__).resolve().parents[3]
    result = dict(ag_version=__version__, git_commit=None, dirty=None)
    try:
        def git(*args):
            return subprocess.run(['git', '-C', str(root), *args], check=True,
                                  capture_output=True, text=True, timeout=10,
                                  env=dict(os.environ, GIT_OPTIONAL_LOCKS='0')).stdout.strip()
        if Path(git('rev-parse', '--show-toplevel')).resolve() != root:
            raise ValueError('Not an ag checkout')
        result.update(git_commit=git('rev-parse', 'HEAD'), dirty=bool(git(
            'status', '--porcelain', '--untracked-files=normal', '--', 'ag/src', 'ag/pyproject.toml')))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    for package in ('rdkit', 'goodvibes'):
        try:
            result[package] = version(package)
        except PackageNotFoundError:
            result[package] = None
    return result


def validate_versions(value):
    if (not isinstance(value, dict)
            or set(value) != {'ag_version', 'git_commit', 'dirty', 'rdkit', 'goodvibes'}
            or not isinstance(value['git_commit'], str)
            or not re.fullmatch(r'[0-9a-f]{40,64}', value['git_commit'])
            or type(value['dirty']) is not bool):
        raise ValueError('Cannot verify actual ag checkout version')
    for key in ('ag_version', 'rdkit', 'goodvibes'):
        text(value[key], key)
    if value['dirty']:
        raise ValueError('Plan requires a clean ag source checkout so its commit identifies the code')


def validate_plan(plan):
    if set(plan) != {'id', 'created_at', 'versions', 'spec'}:
        raise ValueError('Invalid autonomy plan fields')
    study.identifier(plan['id'])
    number(plan['created_at'])
    validate_versions(plan['versions'])
    spec = plan['spec']
    required = {
            'goal', 'comparison_groups', 'method_policy', 'mechanism_scope',
            'system_rules', 'estimated_hours', 'attempt_limit', 'valid_until'}
    if (not isinstance(spec, dict) or not required <= set(spec)
            or set(spec) - required - {'submission_policy'}):
        raise ValueError('Plan requires goal, groups, method, mechanism, system rules, time and limits')
    if 'submission_policy' in spec:
        from ag.autonomy_policy import validate_plan_bounds
        validate_plan_bounds(spec['submission_policy'])
    for key in ('goal', 'method_policy', 'mechanism_scope'):
        text(spec[key], key)
    groups = spec['comparison_groups']
    if not isinstance(groups, list) or not groups:
        raise ValueError('comparison_groups must be a nonempty list')
    for group in groups:
        text(group, 'comparison group')
    if not isinstance(spec['system_rules'], dict) or set(spec['system_rules']) != {'main', 'small'}:
        raise ValueError('system_rules requires main and small criteria')
    for rule in spec['system_rules'].values():
        text(rule, 'system rule')
    if number(spec['estimated_hours']) <= 0:
        raise ValueError('estimated_hours must be positive')
    if type(spec['attempt_limit']) is not int or spec['attempt_limit'] < 1:
        raise ValueError('attempt_limit must be a positive integer')
    if number(spec['valid_until']) <= plan['created_at']:
        raise ValueError('Plan validity must end after creation')


def initial():
    return dict(schema='ag-autonomy/1', phase='ended', paused=False, plans={},
                current_plan=None, current_round=None, rounds={}, lease=None, runs={},
                summary='', pending=[], objects={},
                totals=dict.fromkeys(COUNTERS, 0), counts={}, updated_at=0)


def idle(state):
    if state['lease'] is not None:
        raise ValueError('End the current run before changing plans')


def bound_plan(state, plan_id, current_versions, at, *, observation=False):
    plan = state['plans'][plan_id]
    if not plan['confirmation']:
        raise ValueError('Plan needs explicit human confirmation')
    if plan['body']['versions'] != current_versions:
        raise ValueError('Plan versions differ from the actual runtime; create and confirm a new plan')
    # Expiry stops new calculation actions, but must not strand evidence from
    # jobs already submitted. Observation still requires the original confirmed
    # plan, toolchain and a separately current wake lease.
    if not observation and at >= plan['body']['spec']['valid_until']:
        raise ValueError('Plan expired')
    return plan


def owner(state, run_id, token_hash, at):
    lease = state['lease']
    if not lease or lease['run_id'] != run_id or lease['token_sha256'] != token_hash:
        raise ValueError('Stale or incorrect run owner')
    if at < lease['started_at'] or at >= lease['run_until'] or at >= lease['expires_at']:
        raise ValueError('Run has reached its 60 minute limit; lease takeover is available at 90 minutes')
    return lease


def eligible(state, run_id, token_hash, current_versions, at, action, expected_sha=None, *, intent_limit=True):
    if action not in ACTIONS:
        raise ValueError('Unknown autonomy action')
    lease = owner(state, run_id, token_hash, at)
    if lease.get('observe_only', False) and action not in READ_ACTIONS:
        raise ValueError('Observe-only lease cannot authorize new actions')
    plan = bound_plan(state, state['current_plan'], current_versions, at,
                      observation=action in READ_ACTIONS)
    if expected_sha is not None and expected_sha != plan['sha256']:
        raise ValueError('Plan hash mismatch')
    if state['phase'] == 'ended' or (state['paused'] and action not in READ_ACTIONS):
        raise ValueError('Autonomy is paused or ended; new actions are blocked')
    if (intent_limit and action == 'prepare'
            and state['rounds'][state['current_round']]['totals']['attempt'] >= plan['body']['spec']['attempt_limit']):
        raise ValueError('Local Attempt intent limit reached; actual submissions still require reconciliation')
    return plan


def _sha256(value, label):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{64}', value):
        raise ValueError(label + ' requires SHA-256')
    return value


def _presubmit_failures(state, object_id):
    """Count each real failure once, independent of scientific remedy classes."""
    failures = {}
    for saved in state.get('submissions', {}).values():
        failure = saved.get('boundary_failure')
        if (saved['round_id'] == state['current_round'] and saved['object_id'] == object_id
                and failure is not None and not failure['dispatched']
                and failure.get('failure_kind') != 'object'):
            failures[(saved['run_id'], saved['attempt_id'])] = failure.get('failure_kind')
    for row in state.get('presubmit_failures', []):
        if row['round_id'] == state['current_round'] and row['object_id'] == object_id:
            failures.setdefault((row['run_id'], row['attempt_id']), 'ssh')
    return failures


def check_presubmit_retry(state, object_id):
    failures = _presubmit_failures(state, object_id)
    # A failed preparation may have no Attempt yet. It still spends this
    # object's failure allowance, never its actual Attempt/scientific budget.
    if len(failures) >= 2:
        raise ObjectRefused('Object already has two actual presubmit failures; 需要你看')
    run_id = (state.get('lease') or {}).get('run_id')
    if any(run == run_id and kind in ('ssh', 'link') for (run, _), kind in failures.items()):
        raise PresubmitDeferred('Transport or link failed for this object in this wake; wait for the next wake')


def _presubmit_object(state, object_id, run_id):
    if not state['lease'] or state['lease']['run_id'] != run_id:
        return
    count = len(_presubmit_failures(state, object_id))
    old = state['objects'].get(object_id)
    obj = dict(old) if isinstance(old, dict) else {}
    obj.update(status='需要你看' if count >= 2 else 'wait_next_wake',
               reason='Pre-dispatch transport failure', presubmit_failures=count,
               round_id=state['current_round'], run_id=run_id)
    state['objects'][object_id] = obj


def _record_ssh_wake(state, run_id, at, *, monitor_only=False):
    run = state['runs'][run_id]
    if run.get('ssh_pause_exempt', False):
        run['ssh_failed_exempt'] = True
        return
    if monitor_only and run.get('available_seen'):
        return  # A successful observation in this wake contradicts a complete outage.
    if not monitor_only:
        run['ssh_failed'] = True
    lease = state['lease']
    # A delayed old owner may retain its own evidence, but cannot turn it into
    # a current action or a new pause of its replacement's run.
    if (not lease or lease['run_id'] != run_id or at >= lease['run_until']
            or run['round_id'] != state['current_round']):
        return
    # Store.load returns journal replay, so insertion order is wake start order
    # even when timestamps tie. UUID sorting would invent a different history.
    wakes = [key for key, value in state['runs'].items() if value['round_id'] == run['round_id']]
    position = wakes.index(run_id)
    # Exempt wakes are neutral; the nearest non-exempt wake determines continuity.
    previous = next((state['runs'][key] for key in reversed(wakes[:position])
                     if not state['runs'][key].get('ssh_pause_exempt', False)), {})
    if run.get('ssh_pause_scope') == 'all-entries':
        report = run.get('link_health', {})
        single_probe = not monitor_only and len(report.get('entries', [])) == 1
        if not single_probe and report.get('status') != 'local_outage':
            return
        run['all_entries_failed'] = True
        previous_failed = previous.get('all_entries_failed', False)
        if not single_probe:
            samples = {row['name']: row['sampled_at'] for row in report['entries']}
            older = previous.get('all_entries_failure_samples')
            if older is not None:
                previous_failed = previous_failed and samples.keys() == older.keys() and all(
                    datetime.fromisoformat(stamp) > datetime.fromisoformat(older[name])
                    for name, stamp in samples.items())
            run['all_entries_failure_samples'] = samples
    else:
        previous_failed = previous.get('ssh_failed', False)
    if previous_failed:
        state['paused'] = True
        if state['phase'] != 'ended':
            state['phase'] = 'paused'


def _link_recheck_view(run, *, run_until):
    settings = run.get('link_recheck')
    if settings is None:
        return None
    result = dict(settings, next_at=None, reason='not_needed')
    if run['link_health']['status'] not in ('relay_outage', 'local_outage'):
        return result
    due = settings['last_checked_at'] + settings['interval_minutes'] * 60
    if settings['attempts'] >= settings['max_attempts']:
        result['reason'] = 'exhausted'
    elif due >= run_until:
        result['reason'] = 'lease_deadline'
    else:
        result.update(next_at=due, reason='scheduled')
    return result


def _apply_link_health(run, report, at):
    from ag import link_health
    link_health.validate(report)
    if report['observed_at'] != at:
        raise ValueError('Link health observation time differs from its event')
    run['link_health'] = deepcopy(report)
    if run.get('ssh_pause_scope') == 'all-entries' and any(row['status'] == 'success' for row in report['entries']):
        run['available_seen'] = True
        run.pop('all_entries_failed', None)
        run.pop('all_entries_failure_samples', None)
    if report['status'] == 'relay_outage':
        # This wake stays exempt even after recovery. Real object failure and
        # submission consumption records remain unchanged; no pause is undone.
        run['ssh_pause_exempt'] = True


def _submission_record(state, data, at):
    """Validate real reservation consumption; intent counters are not evidence."""
    fields = {'record', 'token_sha256', 'versions'}
    if (set(data) not in (fields, fields | {'failure_accounting'})
            or ('failure_accounting' in data and data['failure_accounting'] != 'separate-presubmit/1')):
        raise ValueError('Invalid submission consumption event')
    record = data['record']
    if not isinstance(record, dict) or set(record) not in (SUBMISSION_FIELDS, SUBMISSION_FIELDS | {'queue_source'}):
        raise ValueError('Invalid submission consumption fields')
    for key in ('attempt_id', 'object_id', 'round_id', 'run_id'):
        study.identifier(record[key])
    for key in ('ownership_sha256', 'plan_sha256', 'rule_sha256'):
        _sha256(record[key], key)
    failure = record['failure_class']
    if failure is not None:
        text(failure, 'failure_class')
        if failure != failure.strip():
            raise ValueError('failure_class must use its exact canonical spelling')
    plan = eligible(state, record['run_id'], data['token_sha256'], data['versions'],
                    at, 'submit', record['plan_sha256'])
    if record['round_id'] != state['current_round']:
        raise ValueError('Submission reservation belongs to another round')
    maximum = record['max_attempts']
    if type(maximum) is not int or not 1 <= maximum <= plan['body']['spec']['attempt_limit']:
        raise ValueError('Submission rule limit exceeds the confirmed plan')
    submissions = state.get('submissions', {})
    if record['attempt_id'] in submissions:
        raise ValueError('Attempt already consumed; never submit it again')
    if any(saved['ownership_sha256'] == record['ownership_sha256'] for saved in submissions.values()):
        raise ValueError('Immutable ownership record already consumed')
    consumed = [saved for saved in submissions.values() if saved['round_id'] == record['round_id']]
    if 'queue_source' in record:
        source = submissions.get(record['queue_source'])
        from ag.autonomy_policy import reroute_limits
        limits = reroute_limits(plan['body']['spec']['submission_policy'])
        if (not source or not limits or source['object_id'] != record['object_id']
                or source['round_id'] != record['round_id'] or source['plan_sha256'] != record['plan_sha256']
                or source['dispatch_started'] is None or failure is not None):
            raise ObjectRefused('Ineligible original submission for a queue handoff')
        check_reroute_count(consumed, record, limits)
    if len(consumed) >= maximum:
        raise _SubmissionLimit('Actual round submission limit reached')
    if len(consumed) * 10 >= maximum * 9:
        raise _SubmissionLimit('Actual round submission count reached 90%; pause required')
    modern = 'failure_accounting' in data
    if modern:
        check_presubmit_retry(state, record['object_id'])
    # Old journal events replay their original accepted counting semantics.
    # Only new driver events distinguish actual pre-dispatch failures.
    if failure is not None and (not modern or failure != 'presubmit') and sum(
            saved['object_id'] == record['object_id'] and saved['failure_class'] == failure
            and (not modern or saved['aborted_before_dispatch'] is None)
            for saved in consumed) >= 2:
        raise ObjectRefused('Object already consumed two remedies for this failure class')
    return record, len(consumed) + 1, maximum


def check_reroute_count(consumptions, record, limits):
    replacements = [v for v in consumptions if 'queue_source' in v and v['round_id'] == record['round_id']]
    if (sum(v['object_id'] == record['object_id'] for v in replacements) >= limits['max_per_object']
            or sum(v['run_id'] == record['run_id'] for v in replacements) >= limits['max_per_wake']):
        raise ObjectRefused('Queue reroute limit reached')


def _submission_reference(state, data, at, *, dispatch):
    required = {'attempt_id', 'ownership_sha256', 'round_id', 'run_id',
                'plan_sha256', 'token_sha256', 'versions'}
    if not dispatch:
        required.add('reason')
    if set(data) != required:
        raise ValueError('Invalid submission outcome event')
    action = 'submit' if dispatch else 'organize'
    eligible(state, data['run_id'], data['token_sha256'], data['versions'], at,
             action, data['plan_sha256'])
    saved = state.get('submissions', {}).get(data['attempt_id'])
    if saved is None or any(saved[key] != data[key] for key in (
            'ownership_sha256', 'round_id', 'run_id', 'plan_sha256')):
        raise ValueError('Submission outcome does not match its consumed reservation')
    if saved['dispatch_started'] is not None or saved['aborted_before_dispatch'] is not None:
        raise ValueError('Submission dispatch or abort already recorded; preserve the reservation')
    if not dispatch:
        text(data['reason'], 'Exact reason submission was not dispatched')
    return saved


def _apply_handoff(state, data, at):
    run = data['run_id']
    eligible(state, run, data['token_sha256'], data['versions'], at, 'cancel', data['plan_sha256'])
    successor = state['submissions'][data['successor']]
    source = state['submissions'][successor['queue_source']]
    if (source['round_id'] != state['current_round'] or successor['round_id'] != state['current_round']
            or successor['plan_sha256'] != data['plan_sha256'] or successor['dispatch_started'] is None):
        raise ValueError('Queue handoff belongs to a different round or undispatched successor')
    entries = state.setdefault('queue_handoffs', {})
    previous = entries.get(source['attempt_id'])
    binding = {k: data[k] for k in ('successor', 'new_job', 'old_job')}
    if previous is None:
        if data['stage'] != 'superseded_cancel_pending':
            raise ValueError('Missing confirmed queue handoff')
        entries[source['attempt_id']] = dict(binding, stage=data['stage'], attempts=[], bound_at=at)
        item = state['objects'].get(source['object_id'])
        item = dict(item) if isinstance(item, dict) else {}
        item.update(status='tracking', attempt_id=successor['attempt_id'], round_id=successor['round_id'],
                    run_id=run, reason='Verified replacement scheduler binding')
        state['objects'][source['object_id']] = item
        return
    if any(binding[k] != previous[k] for k in binding) or previous['stage'] == 'departed':
        raise ValueError('Queue handoff binding or completion changed')
    if data['stage'] == 'departed':
        if data['observation'] != 'departed':
            raise ValueError('Queue departure requires an exact scheduler observation')
        previous.update(stage='departed', departed_at=at)
    elif data['stage'] in ('cancel_dispatch', 'superseded_started_before_cancel'):
        attempts = previous['attempts']
        if (any(v['run_id'] == run for v in attempts) or
                sum(v['run_id'] == run for h in entries.values() for v in h['attempts']) >= 2):
            raise ObjectRefused('This wake already consumed its cancellation allowance')
        attempts.append(dict(run_id=run, at=at, stage=data['stage'], observed_state=data['observation']))
    elif data['stage'] == 'cancel_response':
        last = previous['attempts'][-1]
        if (last['run_id'] != run or 'response' in last
                or data['observation'] not in ('acknowledged', 'scheduler_error', 'response_lost')):
            raise ValueError('Cancellation response differs from the current dispatch')
        last.update(response=data['observation'], response_at=at)
    else:
        raise ValueError('Invalid queue handoff transition')


def apply(previous, event):
    """Validate and replay every transition, including ownership and counters."""
    op, at, data = event['op'], number(event['at']), event['data']
    if not isinstance(data, dict):
        raise ValueError('Invalid autonomy event data')
    if previous is None:
        if op != 'init' or data:
            raise ValueError('Autonomy journal must start with init')
        state = initial()
    else:
        state = deepcopy(previous)
        if at < state['updated_at']:
            raise ValueError('Autonomy clock moved backwards')
        if op == 'plan':
            idle(state)
            body = data['body']
            validate_plan(body)
            if body['created_at'] != at or body['id'] in state['plans']:
                raise ValueError('Duplicate or inconsistent plan')
            if data['sha256'] != sha256(disk.encode(body)).hexdigest():
                raise ValueError('Plan hash mismatch')
            state['plans'][body['id']] = dict(body=body, sha256=data['sha256'], confirmation=None)
        elif op == 'confirm':
            idle(state)
            plan = state['plans'][data['plan_id']]
            if plan['confirmation'] or data['sha256'] != plan['sha256']:
                raise ValueError('Plan already confirmed or hash mismatch')
            if data['versions'] != plan['body']['versions'] or at >= plan['body']['spec']['valid_until']:
                raise ValueError('Plan expired or versions changed')
            text(data['quote'], 'Human confirmation quote')
            plan['confirmation'] = dict(at=at, quote=data['quote'], sha256=data['sha256'])
        elif op == 'begin':
            idle(state)
            if state['phase'] != 'ended':
                raise ValueError('End the current authorization round before explicitly beginning another')
            plan = bound_plan(state, data['plan_id'], data['versions'], at)
            text(data['quote'], 'Explicit human confirmation of a new authorization round')
            round_id = study.identifier(data['round_id'])
            if round_id in state['rounds']:
                raise ValueError('Authorization round identity already used')
            state['rounds'][round_id] = dict(started_at=at, ended_at=None, quote=data['quote'],
                plan_ids=[data['plan_id']], initial_plan_sha256=plan['sha256'],
                totals=dict.fromkeys(COUNTERS, 0))
            state['current_round'] = round_id
            state['current_plan'] = data['plan_id']
            state['phase'] = 'paused' if state['paused'] else 'running'
        elif op == 'start':
            observe_only = data.get('observe_only', False)
            if type(observe_only) is not bool:
                raise ValueError('observe_only must be a boolean')
            if observe_only and data['plan_id'] != state['current_plan']:
                raise ValueError('Observe-only lease requires the current round and current plan')
            bound_plan(state, data['plan_id'], data['versions'], at, observation=observe_only)
            if state['phase'] == 'ended' or state['current_round'] is None:
                raise ValueError('Authorization round ended; explicit begin with human confirmation is required')
            old = state['lease']
            if old:
                if at < old['expires_at']:
                    raise ValueError('Another run holds the lease')
                text(data['takeover_reason'], 'Explicit takeover reason')
                if data['previous_lease'] != old:
                    raise ValueError('Takeover evidence mismatch')
                state['runs'][old['run_id']]['ended_at'] = at
                state['runs'][old['run_id']]['outcome'] = 'expired-takeover'
            elif data['previous_lease'] is not None or data['takeover_reason'] is not None:
                raise ValueError('No expired lease to take over')
            run_id = study.identifier(data['run_id'])
            if run_id in state['runs'] or not re.fullmatch('[0-9a-f]{64}', data['token_sha256']):
                raise ValueError('Invalid or reused run identity')
            text(data['owner'], 'owner')
            state['lease'] = dict(run_id=run_id, round_id=state['current_round'], owner=data['owner'], token_sha256=data['token_sha256'],
                                  started_at=at, run_until=at + RUN_SECONDS, expires_at=at + LEASE_SECONDS)
            state['runs'][run_id] = dict(owner=data['owner'], plan_id=data['plan_id'], round_id=state['current_round'], started_at=at,
                                         ended_at=None, outcome=None, totals=dict.fromkeys(COUNTERS, 0))
            holder_fields = {'holder_pid', 'holder_started_at', 'holder_host_sha256'}
            if holder_fields.intersection(data):
                if (not holder_fields.issubset(data) or type(data['holder_pid']) is not int
                        or not 0 < data['holder_pid'] <= 2**31 - 1
                        or datetime.fromisoformat(data['holder_started_at']).tzinfo != timezone.utc):
                    raise ValueError('Invalid lease holder process identity')
                _sha256(data['holder_host_sha256'], 'Lease holder host')
                state['lease'].update({key: data[key] for key in holder_fields})
            # Omit the optional field for ordinary starts, including replay of
            # old events: changing historical state shapes breaks verification.
            if observe_only:
                state['lease']['observe_only'] = True
                state['runs'][run_id]['observe_only'] = True
            if 'link_health' in data:
                settings = data['link_recheck']
                from ag.config import link_recheck_settings
                expected = link_recheck_settings({'autonomy': settings})
                if settings != expected:
                    raise ValueError('Invalid link recheck settings')
                run = state['runs'][run_id]
                if data.get('ssh_pause_scope') == 'all-entries':
                    run['ssh_pause_scope'] = 'all-entries'
                _apply_link_health(run, data['link_health'], at)
                run['link_recheck'] = dict(interval_minutes=settings['link_recheck_interval_minutes'],
                    max_attempts=settings['link_recheck_max_attempts'], attempts=0, last_checked_at=at)
            plans = state['rounds'][state['current_round']]['plan_ids']
            if data['plan_id'] not in plans:
                plans.append(data['plan_id'])
            state['current_plan'] = data['plan_id']
            if (data.get('ssh_pause_scope') == 'all-entries'
                    and data['link_health']['status'] == 'local_outage'):
                _record_ssh_wake(state, run_id, at, monitor_only=True)
            state['phase'] = 'paused' if state['paused'] else 'running'
        elif op in ('link_observation', 'link_recheck'):
            if set(data) != {'run_id', 'token_sha256', 'versions', 'plan_sha256', 'report'}:
                raise ValueError('Invalid link observation event')
            eligible(state, data['run_id'], data['token_sha256'], data['versions'], at,
                     'organize', data['plan_sha256'])
            run = state['runs'][data['run_id']]
            if 'link_recheck' not in run:
                raise ValueError('This wake predates link checks; start a new wake')
            if op == 'link_recheck':
                schedule = _link_recheck_view(run, run_until=state['lease']['run_until'])
                if schedule['next_at'] is None or at < schedule['next_at']:
                    raise ValueError('Link recheck is not due or has reached its bound')
                run['link_recheck']['attempts'] += 1
                run['link_recheck']['last_checked_at'] = at
            elif (run['link_health']['status'] not in ('relay_outage', 'local_outage')
                  and data['report']['status'] in ('relay_outage', 'local_outage')):
                run['link_recheck']['last_checked_at'] = at
            _apply_link_health(run, data['report'], at)
            if run.get('ssh_pause_scope') == 'all-entries' and data['report']['status'] == 'local_outage':
                _record_ssh_wake(state, data['run_id'], at, monitor_only=True)
        elif op == 'pause':
            text(data['reason'], 'Pause reason')
            state['paused'] = True
            if state['phase'] != 'ended':
                state['phase'] = 'paused'
        elif op == 'manual_takeover':
            if set(data) != {'previous_lease', 'writer_id', 'study_key', 'reason'}:
                raise ValueError('Invalid manual takeover evidence')
            old = state['lease']
            if (not state['paused'] or state['phase'] != 'paused' or old is None
                    or old != data['previous_lease'] or at < old['expires_at']):
                raise ValueError('Manual takeover requires a paused round and an exactly expired lease')
            if not isinstance(data['writer_id'], str) or not re.fullmatch('[0-9a-f]{32}', data['writer_id']):
                raise ValueError('Invalid manual writer identity')
            _sha256(data['study_key'], 'Manual writer study key')
            text(data['reason'], 'Manual takeover reason')
            state['runs'][old['run_id']].update(ended_at=at, outcome='manual-takeover')
            state['lease'] = None
        elif op == 'unknown_reconciled':
            eligible(state, data['run_id'], data['token_sha256'], data['versions'], at,
                     'observe', data['plan_sha256'])
            proof = data['proof']
            saved = state['submissions'][proof['attempt_id']]
            if (saved['round_id'] != state['current_round'] or saved['run_id'] == data['run_id']
                    or saved['ownership_sha256'] != proof['ownership_sha256']
                    or saved['object_id'] != proof['object_id']
                    or saved.get('boundary_failure', {}).get('failure_kind') != 'unknown_pending_reconcile'):
                raise ValueError('UNKNOWN reconciliation does not match the dispatched object')
            if proof['kind'] == 'unknown':
                if 'observations' not in proof or proof['attempt_id'] in state.get('manual_resolutions', {}):
                    raise ValueError('Missing automatic absence proof or conflicting manual decision')
                state.setdefault('auto_resolutions', {}).setdefault(proof['attempt_id'], dict(proof, at=at))
                outcome = 'reconciled_absent'
            elif proof['kind'] == 'bound' and proof.get('job_id'):
                outcome = 'tracking'
            else:
                raise ValueError('Unknown reconciliation outcome')
            obj = state['objects'].get(saved['object_id'])
            if not isinstance(obj, dict):
                obj = {}
            if obj.get('attempt_id') == proof['attempt_id']:
                pending = saved['object_id'] + ': 需要你看 — ' + obj.get('reason', '')
                if pending in state['pending']:
                    state['pending'].remove(pending)
            obj.update(status=outcome, attempt_id=proof['attempt_id'], round_id=saved['round_id'],
                       run_id=data['run_id'], reason='Read-only scheduler and directory reconciliation')
            state['objects'][saved['object_id']] = obj
        elif op == 'manual_resolution':
            if set(data) != {'attempt_id', 'object_id', 'ownership_sha256',
                             'status_sha256', 'evidence_sha256', 'kind', 'quote'}:
                raise ValueError('Invalid manual Attempt resolution event')
            text(data['quote'], 'Verbatim human Attempt resolution quote')
            for key in ('ownership_sha256', 'status_sha256', 'evidence_sha256'):
                _sha256(data[key], key)
            saved = state.get('submissions', {}).get(data['attempt_id'])
            if (saved is None or data['kind'] not in ('cancelled', 'unknown')
                    or saved['round_id'] != state['current_round']
                    or any(saved[key] != data[key] for key in ('object_id', 'ownership_sha256'))):
                raise ValueError('Manual resolution must bind a consumed Attempt in the current round')
            resolutions = state.setdefault('manual_resolutions', {})
            if data['attempt_id'] in resolutions or data['attempt_id'] in state.get('auto_resolutions', {}):
                raise ValueError('Attempt already has a manual resolution')
            resolutions[data['attempt_id']] = dict(data, at=at)
        elif op == 'submission_consume':
            record, consumed, maximum = _submission_record(state, data, at)
            state.setdefault('submissions', {})[record['attempt_id']] = dict(
                record, plan_id=state['current_plan'], at=at,
                owner_token_sha256=data['token_sha256'],
                dispatch_started=None, aborted_before_dispatch=None)
            if consumed * 10 >= maximum * 9:
                # This reservation remains consumed, but cannot dispatch after
                # this pause. The caller records a pre-dispatch abort and keeps
                # its historical Attempt count; there is no final-job exception.
                state['paused'] = True
                state['phase'] = 'paused'
                state['submission_pause'] = dict(at=at, attempt_id=record['attempt_id'],
                    round_id=record['round_id'], reason='Actual round submission count reached 90%')
        elif op == 'queue_handoff':
            _apply_handoff(state, data, at)
        elif op in ('submission_dispatch', 'submission_abort'):
            dispatch = op == 'submission_dispatch'
            saved = _submission_reference(state, data, at, dispatch=dispatch)
            if dispatch:
                saved['dispatch_started'] = {'at': at}
            else:
                saved['aborted_before_dispatch'] = {'at': at, 'reason': data['reason']}
        elif op == 'submission_boundary_failure':
            fields = {'attempt_id', 'ownership_sha256', 'run_id', 'token_sha256', 'dispatched', 'reason'}
            if set(data) not in (fields, fields | {'failure_kind'}):
                raise ValueError('Invalid submission boundary failure event')
            kind = data.get('failure_kind')
            if 'failure_kind' in data and kind not in ('ssh', 'link', 'object', 'global', 'unknown_pending_reconcile'):
                raise ValueError('Invalid submission failure kind')
            saved = state.get('submissions', {}).get(data['attempt_id'])
            if (saved is None or saved['ownership_sha256'] != data['ownership_sha256']
                    or saved['run_id'] != data['run_id']
                    or saved['owner_token_sha256'] != data['token_sha256']):
                raise ValueError('Submission failure must belong to its original reservation owner')
            if (type(data['dispatched']) is not bool
                    or data['dispatched'] != (saved['dispatch_started'] is not None)):
                raise ValueError('Submission failure contradicts the durable dispatch boundary')
            text(data['reason'], 'Submission boundary failure reason')
            if 'boundary_failure' in saved:
                raise ValueError('Submission boundary failure already recorded')
            saved['boundary_failure'] = {'at': at, 'dispatched': data['dispatched'], 'reason': data['reason']}
            if kind is not None:
                saved['boundary_failure']['failure_kind'] = kind
            if not data['dispatched'] and saved['aborted_before_dispatch'] is None:
                saved['aborted_before_dispatch'] = {'at': at, 'reason': data['reason']}
            if kind == 'ssh':
                _record_ssh_wake(state, saved['run_id'], at)
                if (state['runs'][saved['run_id']].get('ssh_pause_scope') == 'all-entries'
                        and saved['round_id'] == state['current_round'] and not data['dispatched']):
                    _presubmit_object(state, saved['object_id'], saved['run_id'])
            if kind == 'unknown_pending_reconcile':
                if not data['dispatched'] or data['reason'] != 'unknown':
                    raise ValueError('UNKNOWN isolation requires a dispatched uncertain outcome')
                if saved['round_id'] == state['current_round']:
                    obj = state['objects'].get(saved['object_id'])
                    if not isinstance(obj, dict):
                        obj = {}
                    state['objects'][saved['object_id']] = obj
                    obj.update(
                        status=kind, attempt_id=saved['attempt_id'], reason='Dispatch outcome uncertain',
                        round_id=saved['round_id'], run_id=saved['run_id'])
            # Old events retain their exact historical projection.
            if kind in (None, 'global') or (data['dispatched'] and kind != 'unknown_pending_reconcile'):
                state['paused'] = True
                if state['phase'] != 'ended':
                    state['phase'] = 'paused'
        elif op == 'presubmit_failure':
            if set(data) != {'round_id', 'run_id', 'token_sha256', 'plan_sha256',
                             'object_id', 'attempt_id', 'reason'}:
                raise ValueError('Invalid pre-consumption failure event')
            owner(state, data['run_id'], data['token_sha256'], at)
            if (data['round_id'] != state['current_round']
                    or data['plan_sha256'] != state['plans'][state['current_plan']]['sha256']):
                raise ValueError('Pre-consumption failure belongs to another round or plan')
            study.identifier(data['object_id'])
            if data['attempt_id'] is not None:
                study.identifier(data['attempt_id'])
                if data['attempt_id'] in state.get('submissions', {}):
                    raise ValueError('Consumed Attempt requires its durable boundary failure')
            text(data['reason'], 'SSH failure reason')
            rows = state.setdefault('presubmit_failures', [])
            if any(row['run_id'] == data['run_id'] and row['object_id'] == data['object_id']
                   and row['attempt_id'] == data['attempt_id'] for row in rows):
                raise ValueError('Pre-consumption failure already recorded')
            rows.append(dict(at=at, **{key: value for key, value in data.items() if key != 'token_sha256'}))
            _record_ssh_wake(state, data['run_id'], at)
            if state['runs'][data['run_id']].get('ssh_pause_scope') == 'all-entries':
                _presubmit_object(state, data['object_id'], data['run_id'])
        elif op == 'object_refused':
            fields = {'run_id', 'token_sha256', 'object_id', 'reason'}
            if set(data) not in (fields, fields | {'unknown_attempt'}):
                raise ValueError('Invalid object refusal event')
            owner(state, data['run_id'], data['token_sha256'], at)
            study.identifier(data['object_id'])
            text(data['reason'], 'Object refusal reason')
            old = state['objects'].get(data['object_id'])
            item = deepcopy(old) if isinstance(old, dict) else {}
            item.update(status='需要你看', reason=data['reason'], round_id=state['current_round'],
                        run_id=data['run_id'])
            if state['runs'][data['run_id']].get('ssh_pause_scope') == 'all-entries':
                item['refusals'] = 1 + (old.get('refusals', 0) if isinstance(old, dict)
                                        and old.get('round_id') == state['current_round'] else 0)
                if isinstance(old, dict) and old.get('status') == 'unknown_pending_reconcile':
                    item['status'] = old['status']
            if 'unknown_attempt' in data:
                source = state['submissions'][data['unknown_attempt']]
                if (source['object_id'] != data['object_id'] or source['round_id'] != state['current_round']
                        or source.get('boundary_failure', {}).get('failure_kind') != 'unknown_pending_reconcile'):
                    raise ValueError('Pending reconciliation must match an isolated dispatch')
                item.update(status='unknown_pending_reconcile', attempt_id=data['unknown_attempt'])
            state['objects'][data['object_id']] = item
            pending = data['object_id'] + ': 需要你看 — ' + data['reason']
            if pending not in state['pending']:
                state['pending'].append(pending)
        elif op == 'waiting':
            if set(data) != {'object_id', 'record_sha256', 'round_id', 'run_id',
                             'plan_sha256', 'token_sha256', 'versions'}:
                raise ValueError('Invalid waiting observation event')
            study.identifier(data['object_id'])
            _sha256(data['record_sha256'], 'Waiting evidence')
            eligible(state, data['run_id'], data['token_sha256'], data['versions'],
                     at, 'submit', data['plan_sha256'])
            if data['round_id'] != state['current_round']:
                raise ValueError('Waiting observation belongs to another round')
            waiting = state.setdefault('waiting', [])
            if any(row['run_id'] == data['run_id'] and row['object_id'] == data['object_id'] for row in waiting):
                raise ValueError('Object already has a waiting observation in this wake')
            waiting.append({key: data[key] for key in (
                'object_id', 'record_sha256', 'round_id', 'run_id', 'plan_sha256')})
            waiting[-1].update(plan_id=state['current_plan'], at=at)
        elif op == 'early-recovered':
            lease = state['lease']
            if (set(data) != {'previous_lease', 'reason', 'pid_check', 'early_seconds'}
                    or state['phase'] != 'paused' or lease is None or data['previous_lease'] != lease
                    or data['early_seconds'] != max(0, lease['expires_at'] - at)):
                raise ValueError('Early recovery does not match the current paused lease')
            text(data['reason'], 'Early recovery reason')
            checks = ('process-exited', 'pid-reused') if 'holder_pid' in lease else ('legacy-confirmed-stopped',)
            if data['pid_check'] not in checks:
                raise ValueError('Invalid early recovery process evidence')
            state['runs'][lease['run_id']].update(ended_at=at, outcome='early-recovered')
            state['lease'] = None
        elif op == 'finish_rejected':
            run_id = data.get('run_id')
            if (set(data) != {'run_id', 'reason'} or run_id != next(reversed(state['runs']), None)
                    or run_id is None or state['runs'][run_id].get('finish_rejection')
                    or data['reason'] not in ('no_active_lease', 'owner_mismatch', 'lease_expired', 'invalid_finish')):
                raise ValueError('Invalid finish rejection audit event')
            state['runs'][run_id]['finish_rejection'] = dict(at=at, reason=data['reason'])
        elif op in ('resume', 'finish', 'end', 'update', 'count', 'recover'):
            if op == 'end' and state['lease'] is None:
                if data['run_id'] is not None or data['token_sha256'] is not None:
                    raise ValueError('No current wake lease; do not reuse a former run identity')
            elif op == 'recover' and data['run_id'] is None and data['token_sha256'] is None:
                old = state['lease']
                if data['previous_lease'] != old:
                    raise ValueError('Recovery lease evidence mismatch')
                if old:
                    if at < old['expires_at']:
                        raise ValueError('Recovery without the owner must wait for lease expiry')
                    state['runs'][old['run_id']].update(ended_at=at, outcome='expired-recovered')
                    state['lease'] = None
            else:
                owner(state, data['run_id'], data['token_sha256'], at)
            if op in ('resume', 'count') and state['lease'].get('observe_only', False):
                raise ValueError('Observe-only lease cannot resume or count new actions')
            if op == 'recover':
                text(data['reason'], 'Recovery reason')
            elif op == 'finish':
                text(data['reason'], 'Finish reason')
                run = state['runs'][data['run_id']]
                run.update(ended_at=at, outcome='finished')
                state['lease'] = None
            elif op == 'end':
                text(data['reason'], 'Explicit end of authorization round')
                if state['phase'] == 'ended' or state['current_round'] is None:
                    raise ValueError('Authorization round is already ended')
                if data['round_id'] != state['current_round']:
                    raise ValueError('Authorization round changed; stale end request rejected')
                if state['lease']:
                    state['runs'][state['lease']['run_id']].update(ended_at=at, outcome='round-ended')
                state['rounds'][state['current_round']]['ended_at'] = at
                state['lease'] = None
                state['phase'] = 'ended'
            elif op == 'resume':
                bound_plan(state, state['current_plan'], data['versions'], at)
                text(data['reason'], 'Explicit resume reason')
                if not state['paused']:
                    raise ValueError('Autonomy is not paused')
                state['paused'] = False
                state['phase'] = 'running'
            elif op == 'update':
                eligible(state, data['run_id'], data['token_sha256'], data['versions'], at, 'organize')
                if not isinstance(data['summary'], str) or not isinstance(data['pending'], list) or not isinstance(data['objects'], dict):
                    raise ValueError('Update requires summary text, pending list and objects mapping')
                for item in data['pending']:
                    text(item, 'Pending decision')
                for key in data['objects']:
                    study.identifier(key)
                state.update(summary=data['summary'], pending=data['pending'], objects=data['objects'])
            else:
                kind = data['kind']
                if kind not in COUNTERS:
                    raise ValueError('Invalid counter kind')
                eligible(state, data['run_id'], data['token_sha256'], data['versions'], at,
                         'prepare' if kind == 'attempt' else kind)
                request_id = study.identifier(data['request_id'])
                if request_id in state['counts']:
                    raise ValueError('Duplicate count event in journal')
                study.identifier(data['object_id'])
                text(data['failure_class'], 'failure_class')
                text(data['evidence'], 'Local intent reference (not submission proof)')
                state['counts'][request_id] = dict(data, plan_id=state['current_plan'], round_id=state['current_round'], at=at)
                state['totals'][kind] += 1
                state['rounds'][state['current_round']]['totals'][kind] += 1
                state['runs'][data['run_id']]['totals'][kind] += 1
        else:
            raise ValueError('Unknown autonomy event')
    state['updated_at'] = at
    return state


def load(store, *, allow_stale=False):
    snapshot, stale = store.load(apply, allow_stale=allow_stale)
    for plan in snapshot['state']['plans'].values():
        raw = store.read('plan-' + plan['body']['id'] + '.json')
        if sha256(raw).hexdigest() != plan['sha256'] or raw != disk.encode(plan['body']):
            raise ValueError('Immutable autonomy plan was changed')
    return snapshot, stale


def public(snapshot):
    result = deepcopy(snapshot)
    state = result['state']
    if state['lease']:
        state['lease'].pop('token_sha256')
    for count in state['counts'].values():
        count.pop('token_sha256')
    for record in state.get('submissions', {}).values():
        record.pop('owner_token_sha256')
    plan = state['plans'].get(state['current_plan'])
    state['plan_sha256'] = plan['sha256'] if plan else None
    state['versions'] = plan['body']['versions'] if plan else None
    if state['runs']:
        run_id = state['lease']['run_id'] if state['lease'] else next(reversed(state['runs']))
        run = state['runs'][run_id]
        if 'link_health' in run:
            result['link_health'] = deepcopy(run['link_health'])
            result['link_recheck'] = _link_recheck_view(run, run_until=run['started_at'] + RUN_SECONDS)
            result['link_recheck'].update(run_id=run_id, run_until=run['started_at'] + RUN_SECONDS)
            if not state['lease'] or now() >= state['lease']['run_until']:
                result['link_recheck'].update(next_at=None, reason='no_active_lease')
    result['submission_counts_verified'] = False
    result['integration'] = 'local state only; actual submission counts require immutable ownership audit'
    return result


def initialize(cfg, name):
    from ag.autonomy_submission import machine_lock
    with locks.study_operation(cfg, name, independent=True), machine_lock():
        _require_no_manual_writer(cfg, name)
        with disk.locked(cfg, name, write=True, initialize=True) as store:
            return public(store.commit(None, 'init', now(), {}, apply))


def create_plan(cfg, name, spec):
    with disk.locked(cfg, name, write=True) as store:
        snapshot, _ = load(store)
        at = now()
        body = dict(id=uuid4().hex, created_at=at, versions=versions(), spec=spec)
        data = dict(body=body, sha256=sha256(disk.encode(body)).hexdigest())
        # Validate before publishing any plan bytes; orphan files are never adopted.
        apply(snapshot['state'], dict(op='plan', at=at, data=data))
        store.exclusive('plan-' + body['id'] + '.json', disk.encode(body))
        store.commit(snapshot, 'plan', at, data, apply)
        return dict(plan_id=body['id'], sha256=data['sha256'], plan=body, confirmed=False)


def confirm(cfg, name, plan_id, plan_sha256, quote):
    with disk.locked(cfg, name, write=True) as store:
        snapshot, _ = load(store)
        return public(store.commit(snapshot, 'confirm', now(), dict(plan_id=plan_id,
                      sha256=plan_sha256, quote=quote, versions=versions()), apply))


def begin(cfg, name, plan_id, quote):
    from ag.autonomy_submission import machine_lock
    with locks.study_operation(cfg, name, independent=True), machine_lock():
        _require_no_manual_writer(cfg, name)
        with disk.locked(cfg, name, write=True) as store:
            snapshot, _ = load(store)
            data = dict(plan_id=plan_id, quote=quote, round_id=uuid4().hex, versions=versions())
            return public(store.commit(snapshot, 'begin', now(), data, apply))


def start(cfg, name, plan_id, owner_name, *, takeover_reason=None, recover=False, observe_only=False,
          holder_pid=None):
    if type(observe_only) is not bool:
        raise ValueError('observe_only must be a boolean')
    from ag.autonomy_submission import machine_lock
    with locks.study_operation(cfg, name, independent=True), machine_lock():
        _require_no_manual_writer(cfg, name)
        return _start(cfg, name, plan_id, owner_name, takeover_reason=takeover_reason,
                      recover=recover, observe_only=observe_only, holder_pid=holder_pid)


def _start(cfg, name, plan_id, owner_name, *, takeover_reason, recover, observe_only, holder_pid):
    with disk.locked(cfg, name, write=True) as store:
        snapshot, stale = load(store, allow_stale=recover)
        old = snapshot['state']['lease']
        if stale and (not old or takeover_reason is None):
            raise ValueError('Stale state requires current-owner recover or expired-lease takeover')
        token, run_id = uuid4().hex, uuid4().hex
        data = dict(plan_id=plan_id, owner=owner_name, run_id=run_id,
                    token_sha256=sha256(token.encode()).hexdigest(), versions=versions(),
                    takeover_reason=takeover_reason, previous_lease=old,
                    recovered_stale_state=stale)
        if observe_only:
            data['observe_only'] = True
        if holder_pid is not None:
            started = _process_start(holder_pid)
            if started is None:
                raise ValueError(f'Lease holder PID {holder_pid} has already exited')
            data.update(holder_pid=holder_pid, holder_started_at=started, holder_host_sha256=_holder_host())
        from ag import link_health
        from ag.config import link_recheck_settings
        at = now()
        data.update(ssh_pause_scope='all-entries', link_health=link_health.read(cfg, now=at), link_recheck=link_recheck_settings(cfg))
        result = public(store.commit(snapshot, 'start', at, data, apply))
        result.update(run_id=run_id, token=token)
        return result


def link_recheck(cfg, name, run_id, token, *, plan_sha256):
    """One due local-cache retest, with no sleeping, new lease or remote call.

    The card waits interruptibly while the already-authorized monitor samples.
    Rechecking an old/missing sample never fabricates recovery.
    """
    from ag import link_health
    with disk.locked(cfg, name, write=True) as store:
        snapshot, _ = load(store)
        at, current_versions = now(), versions()
        token_hash = sha256(token.encode()).hexdigest()
        eligible(snapshot['state'], run_id, token_hash, current_versions, at, 'organize', plan_sha256)
        run = snapshot['state']['runs'][run_id]
        schedule = _link_recheck_view(run, run_until=snapshot['state']['lease']['run_until'])
        if schedule is None or schedule['next_at'] is None or at < schedule['next_at']:
            return dict(public(snapshot), rechecked=False)
        report = link_health.read(cfg, now=at)
        data = dict(run_id=run_id, token_sha256=token_hash, versions=current_versions,
                    plan_sha256=plan_sha256, report=report)
        return dict(public(store.commit(snapshot, 'link_recheck', at, data, apply)), rechecked=True)


def pause(cfg, name, reason):
    with disk.locked(cfg, name, write=True) as store:
        snapshot, _ = load(store)
        return public(store.commit(snapshot, 'pause', now(), dict(reason=reason), apply))


def pause_if_current_owner(cfg, name, run_id, token, reason):
    """An expired owner may report a stop, but cannot pause its successor."""
    if not isinstance(token, str) or not token:
        return False
    with disk.locked(cfg, name, write=True) as store:
        snapshot, _ = load(store)
        lease = snapshot['state']['lease']
        if (lease is None or lease['run_id'] != run_id
                or lease['token_sha256'] != sha256(token.encode()).hexdigest()):
            return False
        store.commit(snapshot, 'pause', now(), dict(reason=reason), apply)
        return True


def change(cfg, name, op, run_id, token, **fields):
    if op not in ('update', 'resume', 'finish', 'end', 'count', 'recover'):
        raise ValueError('Invalid run operation')
    from ag.autonomy_submission import machine_lock
    if op == 'resume':
        with locks.study_operation(cfg, name, independent=True), machine_lock():
            _require_no_manual_writer(cfg, name)
            return _change(cfg, name, op, run_id, token, **fields)
    return _change(cfg, name, op, run_id, token, **fields)


def _process_start(pid):
    """Read only the local process birth time. Ambiguous results are failures."""
    if type(pid) is not int or not 0 < pid <= 2**31 - 1:
        raise ValueError('Holder PID must be a positive local process ID')
    try:
        os.kill(pid, 0)
        observed = subprocess.run(
            ['/bin/ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True,
            env={**os.environ, 'LC_ALL': 'C', 'TZ': 'UTC'}, timeout=5)
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError('Cannot verify the local lease holder process') from exc
    if observed.returncode or observed.stderr:
        raise ValueError('Cannot verify the local lease holder process')
    try:
        return datetime.strptime(observed.stdout.strip(), '%a %b %d %H:%M:%S %Y').replace(
            tzinfo=timezone.utc).isoformat()
    except ValueError as exc:
        raise ValueError('Cannot verify the local lease holder start time') from exc


def _holder_host():
    # PID equality and lstart are only meaningful within the same OS boot.
    try:
        if sys.platform == 'darwin':
            boot = subprocess.run(['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid'], capture_output=True,
                                  text=True, check=True, timeout=5).stdout
        elif sys.platform.startswith('linux'):
            boot = Path('/proc/sys/kernel/random/boot_id').read_text()
        else:
            raise ValueError('Local PID verification is unsupported on this OS')
        return sha256(UUID(boot.strip()).bytes).hexdigest()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError('Cannot verify the OS boot identity of the lease holder') from exc


def recover_early(cfg, name, reason, *, confirm_process_stopped=False):
    """Clear a paused lease using local process evidence or legacy confirmation."""
    text(reason, 'Early recovery reason')
    with disk.locked(cfg, name, write=True) as store:
        snapshot, _ = load(store, allow_stale=True)
        state = snapshot['state']
        lease = state['lease']
        if state['phase'] != 'paused' or lease is None:
            raise ValueError('Early recovery requires a paused study with a current lease')
        if 'holder_pid' in lease:
            if lease['holder_host_sha256'] != _holder_host():
                raise ValueError('Early recovery requires the OS boot session that recorded the lease holder PID')
            pid = lease['holder_pid']
            started = _process_start(pid)
            if started == lease['holder_started_at']:
                raise ValueError(f'Lease holder PID {pid} is still running')
            check = 'process-exited' if started is None else 'pid-reused'
        elif confirm_process_stopped:
            check = 'legacy-confirmed-stopped'
        else:
            raise ValueError('Legacy lease requires --confirm-process-stopped')
        at = now()
        result = public(store.commit(snapshot, 'early-recovered', at, dict(
            previous_lease=lease, reason=reason, pid_check=check,
            early_seconds=max(0, lease['expires_at'] - at)), apply))
        result['in_flight_warning'] = (
            'Lease recovered while paused. Use read-only ag status to check in-flight and UNKNOWN Attempts '
            'before resuming; remote operations already dispatched are unaffected.')
        return result


def _change(cfg, name, op, run_id, token, **fields):
    with disk.locked(cfg, name, write=True) as store:
        snapshot, stale = load(store, allow_stale=op == 'recover')
        data = dict(fields, run_id=run_id, token_sha256=sha256(token.encode()).hexdigest() if token else None)
        if op not in ('finish', 'end', 'recover'):
            data['versions'] = versions()
        at = now()
        inactive_end = op == 'end' and snapshot['state']['lease'] is None
        if op == 'finish':
            state = snapshot['state']
            try:
                owner(state, run_id, data['token_sha256'], at)
                text(data.get('reason'), 'Finish reason')
            except ValueError:
                latest = next(reversed(state['runs']), None)
                if run_id is not None and run_id == latest and not state['runs'][run_id].get('finish_rejection'):
                    lease = state['lease']
                    if not lease:
                        reason = 'no_active_lease'
                    elif lease['token_sha256'] != data['token_sha256']:
                        reason = 'owner_mismatch'
                    elif at >= lease['run_until']:
                        reason = 'lease_expired'
                    else:
                        reason = 'invalid_finish'
                    store.commit(snapshot, 'finish_rejected', max(at, state['updated_at']),
                                 dict(run_id=run_id, reason=reason), apply)
                raise
        elif not inactive_end and (op != 'recover' or run_id is not None or token is not None):
            owner(snapshot['state'], run_id, data['token_sha256'], at)
        if op in ('resume', 'count') and snapshot['state']['lease'].get('observe_only', False):
            raise ValueError('Observe-only lease cannot resume or count new actions')
        if op == 'count' and fields.get('request_id') in snapshot['state']['counts']:
            saved = snapshot['state']['counts'][fields['request_id']]
            if {k: v for k, v in saved.items() if k not in ('plan_id', 'round_id', 'at')} != data:
                raise ValueError('Count request ID reused with different content or run')
            # An acknowledgement only; no action eligibility or counter increment.
            return dict(public(snapshot), duplicate=True)
        if op == 'recover':
            lease = snapshot['state']['lease']
            if not stale and not (lease and at >= lease['expires_at'] and run_id is None and token is None):
                raise ValueError('State is current; no recovery needed')
            data['previous_lease'] = lease
        return public(store.commit(snapshot, op, at, data, apply))


def status(cfg, name):
    with disk.locked(cfg, name) as store:
        snapshot, _ = load(store)
        return public(snapshot)


def resolve_attempt(cfg, name, attempt_id, quote):
    """Record a human decision from verified local observations, without IO.

    The old Attempt and its claim remain untouched. A later new Attempt still
    requires the current plan, rule, owner, resource and byte checks.
    """
    from ag import autonomy_submission
    text(quote, 'Verbatim human Attempt resolution quote')
    study.identifier(attempt_id)
    with disk.locked(cfg, name) as store:
        snapshot, _ = load(store)
    prepared = autonomy_submission.prepare_resolution_evidence(cfg, snapshot['state'], attempt_id)
    with (locks.study_operation(cfg, name), autonomy_submission.machine_lock(),
          disk.locked(cfg, name, write=True) as store):
        snapshot, _ = load(store)
        data = autonomy_submission.verify_resolution_evidence(cfg, snapshot['state'], prepared)
        store.verify_lock()
        result = public(store.commit(snapshot, 'manual_resolution', now(), dict(data, quote=quote), apply))
    result['effect'] = ('Local resolution only; no resumption, job action, old Attempt retry, '
                        'submission-count reset or submission authorization')
    return result


def reconcile_unknown(cfg, name, attempt_id, run_id, token, plan_sha256, *, transport=None):
    """Refresh one uncertain dispatch using only the existing read-only status protocol."""
    from ag import attempt, autonomy_submission, status as jobs
    from ag.cli import ObservationTransport
    from ag.config import for_manifest
    from ag.transport import SSHTransport

    def check_owner():
        return check(cfg, name, run_id, token, action='observe', plan_sha256=plan_sha256)

    current = check_owner()['state']
    saved = current.get('submissions', {}).get(attempt_id)
    if (not saved or saved['round_id'] != current['current_round'] or saved['run_id'] == run_id
            or saved.get('boundary_failure', {}).get('failure_kind') != 'unknown_pending_reconcile'
            or attempt_id in current.get('manual_resolutions', {})):
        raise ObjectRefused('Reconciliation requires an isolated dispatch from an earlier wake of this round')
    if autonomy_submission._remedy_previous(current, saved['object_id'], None)['attempt_id'] != attempt_id:
        raise ObjectRefused('A newer Attempt already exists for this object')
    path = attempt.find(cfg, attempt_id)
    if path.parent.parent.name != name:
        raise ValueError('UNKNOWN source study differs')
    selected = for_manifest(cfg, attempt.read_manifest(path))
    reader = ObservationTransport(transport or SSHTransport(selected, read_only=True), check_owner)

    def publication():
        return observation_publication_guard(cfg, name, run_id, token, action='observe', plan_sha256=plan_sha256)

    try:
        observed = jobs.check(selected, path, reader, publication=publication, reconcile_unknown=True)
        if observed.get('job_id') is not None:
            prepared = None
        else:
            prepared = autonomy_submission.prepare_resolution_evidence(cfg, current, attempt_id, automatic=True)
    except PublicationRefused:
        raise
    except (ValueError, OSError) as exc:
        check_owner()
        object_refused(cfg, name, run_id, token, saved['object_id'], str(exc), unknown_attempt=attempt_id)
        return dict(attempt_id=attempt_id, status='unknown_pending_reconcile', reason=str(exc))
    with (locks.study_operation(cfg, name), autonomy_submission.machine_lock(),
          disk.locked(cfg, name, write=True) as store):
        snapshot, _ = load(store)
        current = snapshot['state']
        at, actual_versions = now(), versions()
        token_hash = sha256(token.encode()).hexdigest()
        eligible(current, run_id, token_hash, actual_versions, at, 'observe', plan_sha256)
        latest = autonomy_submission._remedy_previous(current, saved['object_id'], None)
        if latest['attempt_id'] != attempt_id:
            raise ObjectRefused('A newer Attempt already exists for this object')
        if prepared is None:
            _, _, _, report, _ = autonomy_submission._resolution_source(cfg, current, attempt_id)
            if report['job_id'] != observed['job_id']:
                raise ObjectRefused('Exact job binding changed during observation')
            proof = dict(kind='bound', attempt_id=attempt_id, object_id=saved['object_id'],
                         ownership_sha256=saved['ownership_sha256'], job_id=report['job_id'])
        else:
            proof = autonomy_submission.verify_resolution_evidence(cfg, current, prepared)
        obj = current['objects'].get(saved['object_id'])
        if (attempt_id in current.get('auto_resolutions', {}) and prepared is not None
                and isinstance(obj, dict) and obj.get('status') == 'reconciled_absent'):
            return dict(attempt_id=attempt_id, status='reconciled_absent')
        data = dict(run_id=run_id, token_sha256=token_hash, versions=actual_versions,
                    plan_sha256=plan_sha256, proof=proof)
        store.commit(snapshot, 'unknown_reconciled', at, data, apply)
    return dict(attempt_id=attempt_id, status='tracking' if prepared is None else 'reconciled_absent')


class _SubmissionGuard:
    """A short local transaction; never retain this object for remote IO."""
    def __init__(self, store, run_id, token, plan_sha256):
        if not isinstance(token, str) or not token:
            raise ValueError('Submission requires the current owner token')
        self._store = store
        self._run_id = study.identifier(run_id)
        self._token_hash = sha256(token.encode()).hexdigest()
        self._plan_sha256 = _sha256(plan_sha256, 'Expected immutable plan')
        self._active = True
        self._snapshot = None

    @property
    def snapshot(self):
        if not self._active:
            raise ValueError('Submission guard is closed; re-enter at the next action boundary')
        return deepcopy(self._snapshot['state'])

    def _recheck(self, action):
        if not self._active:
            raise ValueError('Submission guard is closed; re-enter at the next action boundary')
        self._snapshot, _ = load(self._store)
        current_versions = versions()
        at = now()
        current = self._snapshot['state']
        if at < current['updated_at']:
            raise ValueError('Autonomy clock moved backwards')
        self._store.verify_lock()
        # A returning stale process cannot use its obsolete token to pause or
        # consume against the replacement holder's current actions.
        owner(current, self._run_id, self._token_hash, at)
        try:
            # Actual preparation uses audited submission consumption at its
            # publication boundary. Preserve intent limits only for legacy
            # count/check and journal replay, never as a second live budget.
            eligible(current, self._run_id, self._token_hash, current_versions,
                     at, action, self._plan_sha256, intent_limit=action != 'prepare')
        except ValueError:
            plan = current['plans'][current['current_plan']]
            invalid = (plan['sha256'] != self._plan_sha256
                       or plan['body']['versions'] != current_versions
                       or at >= plan['body']['spec']['valid_until'])
            if action not in READ_ACTIONS and invalid and not current['paused']:
                self._snapshot = self._store.commit(self._snapshot, 'pause', at,
                    {'reason': 'Submission boundary rejected: plan hash, runtime versions or plan validity changed'}, apply)
            raise
        return at, current_versions

    def check_current(self, action='submit'):
        """Recheck after local validation, immediately before its side effect."""
        self._recheck(action)
        return self.snapshot

    def check_link(self, cfg, *, cluster=None):
        """Use current cache evidence at an existing action boundary, never route around it."""
        from ag import link_health
        at, current_versions = self._recheck('submit')
        report = link_health.read(cfg, now=at)
        run = self._snapshot['state']['runs'][self._run_id]
        # Persist changes, not every unchanged action-boundary age. The latest
        # precise ages are still returned by start and the bounded recheck.
        if ('link_recheck' in run and
                (run['link_health']['status'] != report['status']
                 or [(r['name'], r['relay_group'], r['status']) for r in run['link_health']['entries']]
                 != [(r['name'], r['relay_group'], r['status']) for r in report['entries']])):
            self._snapshot = self._store.commit(self._snapshot, 'link_observation', at,
                dict(run_id=self._run_id, token_sha256=self._token_hash, versions=current_versions,
                     plan_sha256=self._plan_sha256, report=report), apply)
        if report['status'] == 'local_outage':
            raise LinkDeferred('All monitor entries failed; defer new actions until fresh evidence')
        target = next((row for row in report['entries'] if row['name'] == cluster), None)
        if target is not None and target['relay_group'] is not None and target['status'] != 'success':
            raise LinkDeferred('Relay entry has no current successful monitor evidence; defer this route')
        return report

    def consume(self, record):
        at, current_versions = self._recheck('submit')
        data = dict(record=deepcopy(record), token_sha256=self._token_hash, versions=current_versions,
                    failure_accounting='separate-presubmit/1')
        if not isinstance(record, dict) or record.get('run_id') != self._run_id:
            raise ValueError('Reservation run differs from the current submission guard')
        try:
            self._snapshot = self._store.commit(self._snapshot, 'submission_consume', at, data, apply)
        except _SubmissionLimit as exc:
            self._snapshot = self._store.commit(self._snapshot, 'pause', at, {'reason': str(exc)}, apply)
            raise
        return deepcopy(self._snapshot)

    def handoff(self, stage, successor, new_job, old_job, *, observation=None):
        at, versions_now = self._recheck('cancel')
        data = dict(stage=stage, successor=successor, new_job=new_job, old_job=old_job, observation=observation,
                    run_id=self._run_id, token_sha256=self._token_hash,
                    plan_sha256=self._plan_sha256, versions=versions_now)
        self._snapshot = self._store.commit(self._snapshot, 'queue_handoff', at, data, apply)

    def validate_consume(self, record):
        """Reject known limits before publishing any immutable reservation."""
        at, current_versions = self._recheck('submit')
        if not isinstance(record, dict) or record.get('run_id') != self._run_id:
            raise ValueError('Reservation run differs from the current submission guard')
        _submission_record(self._snapshot['state'], dict(record=deepcopy(record),
            token_sha256=self._token_hash, versions=current_versions,
            failure_accounting='separate-presubmit/1'), at)

    def pause(self, reason):
        at, _ = self._recheck('organize')
        self._snapshot = self._store.commit(self._snapshot, 'pause', at, {'reason': reason}, apply)
        return deepcopy(self._snapshot)

    def _outcome(self, attempt_id, *, dispatch, reason=None):
        at, current_versions = self._recheck('submit' if dispatch else 'organize')
        saved = self._snapshot['state'].get('submissions', {}).get(study.identifier(attempt_id))
        if saved is None:
            raise ValueError('No consumed submission reservation for this Attempt')
        data = dict(attempt_id=attempt_id, ownership_sha256=saved['ownership_sha256'],
                    round_id=self._snapshot['state']['current_round'], run_id=self._run_id,
                    plan_sha256=self._plan_sha256, token_sha256=self._token_hash, versions=current_versions)
        if not dispatch:
            data['reason'] = reason
        self._snapshot = self._store.commit(self._snapshot,
            'submission_dispatch' if dispatch else 'submission_abort', at, data, apply)
        return deepcopy(self._snapshot)

    def dispatch_started(self, attempt_id):
        """Persist immediately before the one scheduler call, never afterwards."""
        return self._outcome(attempt_id, dispatch=True)

    def abort_before_dispatch(self, attempt_id, reason):
        """The live owner may close an undispatched reservation even if paused."""
        return self._outcome(attempt_id, dispatch=False, reason=reason)

    def waiting(self, object_id, record_sha256):
        """Bind one complete no-placement selection per object and wake."""
        at, current_versions = self._recheck('submit')
        data = dict(object_id=object_id, record_sha256=record_sha256,
                    round_id=self._snapshot['state']['current_round'], run_id=self._run_id,
                    plan_sha256=self._plan_sha256, token_sha256=self._token_hash, versions=current_versions)
        self._snapshot = self._store.commit(self._snapshot, 'waiting', at, data, apply)
        return deepcopy(self._snapshot)


@contextmanager
def submission_guard(cfg, name, run_id, token, *, plan_sha256):
    """Recheck and consume under a short study mutex, NEVER across remote IO.

    The caller must already hold the machine-wide submission lock, reconcile
    immutable ownership evidence and actual global usage, and re-enter for each
    remote side-effect boundary. This guard does not authenticate caller dicts.
    """
    with disk.locked(cfg, name, write=True) as store:
        guard = _SubmissionGuard(store, run_id, token, plan_sha256)
        try:
            guard._recheck('submit')
            yield guard
        finally:
            guard._active = False


def boundary_failure(cfg, name, attempt_id, ownership_sha256, *, run_id, token, dispatched, reason,
                     failure_kind=None):
    """Record only an existing owner's outcome after pause/expiry/lost lease.

    Caller holds the machine submission lock. The original secret token binds
    this exact consumed Attempt, not the current lease. It cannot authorize any
    new work, abort a dispatched request, or alter another owner's reservation.
    A dispatched UNKNOWN always remains reserved, including after a takeover.
    """
    if not isinstance(token, str) or not token:
        raise ValueError('Submission failure requires the original owner token')
    data = dict(attempt_id=attempt_id, ownership_sha256=ownership_sha256, run_id=run_id,
                token_sha256=sha256(token.encode()).hexdigest(), dispatched=dispatched, reason=reason)
    if failure_kind is not None:
        data['failure_kind'] = failure_kind
    with disk.locked(cfg, name, write=True) as store:
        snapshot, _ = load(store)
        at = now()
        saved = snapshot['state'].get('submissions', {}).get(attempt_id)
        if saved is not None and 'boundary_failure' in saved:
            previous = saved['boundary_failure']
            if (saved['ownership_sha256'] == ownership_sha256 and saved['run_id'] == run_id
                    and saved['owner_token_sha256'] == data['token_sha256']
                    and type(dispatched) is bool and previous['dispatched'] == dispatched
                    and previous['reason'] == reason and previous.get('failure_kind') == failure_kind):
                return public(snapshot)  # acknowledgement, never another write or permit
        return public(store.commit(snapshot, 'submission_boundary_failure', at, data, apply))


def record_presubmit_failure(cfg, name, run_id, token, *, object_id, attempt_id, plan_sha256, reason):
    """Record an actual SSH failure once; this never consumes or retries work."""
    from ag.autonomy_submission import machine_lock
    if not isinstance(token, str) or not token:
        return False
    token_hash = sha256(token.encode()).hexdigest()
    with machine_lock(), disk.locked(cfg, name, write=True) as store:
        snapshot, _ = load(store)
        current, at = snapshot['state'], now()
        lease = current['lease']
        if not lease or lease['run_id'] != run_id or lease['token_sha256'] != token_hash:
            return False
        # A network failure must not hide an independently expired/changed
        # authorization. Only the still-current owner can record this pause.
        try:
            current_versions = versions()
            eligible(current, run_id, token_hash, current_versions, at, 'organize', plan_sha256)
            bound_plan(current, current['current_plan'], current_versions, at)
        except ValueError:
            store.commit(snapshot, 'pause', at, {'reason': 'SSH failure returned after authorization changed'}, apply)
            return False
        saved = current.get('submissions', {}).get(attempt_id)
        if saved is not None:
            if (saved['run_id'] == run_id and saved['owner_token_sha256'] == token_hash
                    and saved.get('boundary_failure', {}).get('failure_kind') == 'ssh'):
                return public(snapshot)  # driver already recorded this exact failure
            raise ValueError('Consumed Attempt requires its durable boundary failure')
        rows = current.get('presubmit_failures', [])
        if any(row['run_id'] == run_id and row['object_id'] == object_id
               and row['attempt_id'] == attempt_id for row in rows):
            return public(snapshot)
        data = dict(round_id=current['current_round'], run_id=run_id, token_sha256=token_hash,
                    plan_sha256=plan_sha256, object_id=object_id, attempt_id=attempt_id, reason=reason)
        return public(store.commit(snapshot, 'presubmit_failure', at, data, apply))


def object_refused(cfg, name, run_id, token, object_id, reason, *, unknown_attempt=None):
    """Mark only the affected branch, without granting or extending ownership."""
    from ag.autonomy_submission import machine_lock
    if not isinstance(token, str) or not token:
        return False
    token_hash = sha256(token.encode()).hexdigest()
    with machine_lock(), disk.locked(cfg, name, write=True) as store:
        snapshot, _ = load(store)
        current, at = snapshot['state'], now()
        try:
            owner(current, run_id, token_hash, at)
        except ValueError:
            return False
        previous = current['objects'].get(object_id)
        if (isinstance(previous, dict) and previous.get('status') in ('需要你看', 'unknown_pending_reconcile')
                and previous.get('reason') == reason and previous.get('run_id') == run_id):
            return public(snapshot)
        data = dict(run_id=run_id, token_sha256=token_hash, object_id=object_id, reason=reason)
        if unknown_attempt is not None:
            from ag.autonomy_submission import _remedy_previous
            if _remedy_previous(current, object_id, None)['attempt_id'] != unknown_attempt:
                raise ObjectRefused('A newer Attempt already exists for this object')
            data['unknown_attempt'] = unknown_attempt
        return public(store.commit(snapshot, 'object_refused', at, data, apply))


@contextmanager
def manual_write_guard(cfg, name, *, action=None, attempt_ids=None, prepare_cluster=None,
                       review_attempt_ids=None):
    """Serialize an operation, retaining durable evidence for submission.

    Untargeted v1 and pre-target prepare registrations remain available for
    legacy callers. Production prepare supplies the configured cluster, and
    local reviews supply their targets (possibly empty).
    """
    if action is not None:
        if review_attempt_ids is not None:
            raise ValueError('Local review targets cannot replace manual action targets')
        if attempt_ids is None:
            attempt_ids = []
        elif isinstance(attempt_ids, list):
            attempt_ids = list(attempt_ids)
        _manual_action(action, attempt_ids)
    elif attempt_ids is not None:
        raise ValueError('Manual writer Attempt IDs require an action')
    elif review_attempt_ids is not None:
        review_attempt_ids = tuple(review_attempt_ids)
    persistent = action == 'submit' or (action in (None, 'prepare') and prepare_cluster is None
                                        and review_attempt_ids is None)
    with locks.study_operation(cfg, name) as root:
        if action == 'prepare' and not persistent:
            from ag.autonomy_submission import ensure_machine_mutex
            ensure_machine_mutex()
        with _manual_writer(cfg, name, root, action, attempt_ids, prepare_cluster,
                            review_attempt_ids, persistent=persistent) as owner:
            yield owner


@contextmanager
def _manual_writer(cfg, name, root, action, attempt_ids, prepare_cluster, review_attempt_ids, *, persistent):
    from ag.autonomy_submission import machine_lock, study_identity, _publish_study_record, _guard_writer_records

    def remount_eligible():
        from ag.attempt import read_manifest
        from ag.config import for_manifest, scheduler_kind, select_cluster

        # Before the Attempt exists, only its configured target can bind
        # prepare. Each drifted claim still needs its own seal and completion.
        if action == 'prepare':
            return (not attempt_ids and prepare_cluster is not None
                    and scheduler_kind(select_cluster(cfg, prepare_cluster)) in ('pbs', 'slurm'))
        targets = attempt_ids if action is not None else review_attempt_ids
        if not targets:
            return False
        manifests = (read_manifest(root / 'attempts' / study.identifier(value)) for value in targets)
        schedulers = {scheduler_kind(for_manifest(cfg, manifest)) for manifest in manifests}
        return schedulers in ({'pbs'}, {'slurm'})

    identity = study_identity(root)
    key = identity['study_key']
    directory = study.local_path(root, root / 'autonomy')
    writer_id = uuid4().hex
    writerfd = None
    try:
        with machine_lock() if persistent else nullcontext():
            with disk.manual_writers(key, create=persistent) as writers:
                records = _guard_writer_records(writers, root, identity, remount_eligible)
                # Keep T274 originals pinned across IO. A fresh scan alone
                # cannot detect a vanished group or a rewritten local pair.
                pinned = {wid: (row['raw'], disk.encode(row['complete']))
                          for wid, row in records.items() if row['claim']['study_device'] != identity['study_device']}
                if action is not None or review_attempt_ids is not None:
                    if any(not row['closed'] for row in records.values()):
                        raise ValueError('An in-flight manual writer already owns the study')
                present = os.path.lexists(directory)
                with disk.locked(cfg, name, write=True) if present else nullcontext() as store:
                    snapshot = load(store)[0] if store else None
                    state = snapshot['state'] if snapshot else None
                    at = number(now())
                    takeover = False
                    if state:
                        if at < state['updated_at']:
                            raise ValueError('Autonomy clock moved backwards')
                        if state['phase'] not in ('ended', 'paused'):
                            raise ValueError('Pause the active autonomous round before manual writes')
                        lease = state['lease']
                        if lease:
                            if state['phase'] != 'paused' or at < lease['expires_at']:
                                raise ValueError('A live autonomous lease excludes manual writes until 90 minutes')
                            takeover = True
                    if state and state['phase'] != 'ended' and any(not row['closed'] for row in records.values()):
                        raise ValueError('An in-flight manual writer already owns the paused study')
                    if persistent:
                        claim = dict(schema='ag-manual-writer/1', writer_id=writer_id,
                                     study_path=str(root), started_at=at, **identity)
                        if action is not None:
                            claim.update(schema='ag-manual-writer/2', action=action,
                                         attempt_ids=list(attempt_ids or []))
                        raw = disk.encode(claim)
                        filename = writer_id + '.claim.json'
                        _publish_study_record(writers, filename, raw, root, identity)
                        writerfd = writers.open(filename, os.O_RDONLY)
                        fcntl.flock(writerfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if takeover:
                        store.commit(snapshot, 'manual_takeover', at, dict(previous_lease=lease,
                            writer_id=writer_id, study_key=identity['study_key'],
                            reason='Manual write took over the paused study after the 90-minute lease expired'), apply)
        try:
            yield dict(writer_id=writer_id, study_key=identity['study_key'], manual_takeover=takeover)
        finally:
            with machine_lock() if persistent else nullcontext():
                if study_identity(root) != identity:
                    raise ValueError('Manual writer study directory identity changed')
                with disk.manual_writers(key) as writers:
                    if writers is None and (persistent or records):
                        raise ValueError('Manual writer registry disappeared; preserve evidence')
                    current = _guard_writer_records(writers, root, identity, remount_eligible)
                    for wid, evidence in pinned.items():
                        row = current.get(wid)
                        if row is None or (row['raw'], disk.encode(row['complete'])) != evidence:
                            raise ValueError('Remounted manual writer evidence changed; preserve evidence')
                    if not persistent and any(not row['closed'] for row in current.values()):
                        raise ValueError('An in-flight manual writer already owns the study')
                    if persistent:
                        row = current.get(writer_id)
                        named = os.stat(filename, dir_fd=writers.fd, follow_symlinks=False)
                        held = os.fstat(writerfd)
                        if (row is None or row['closed'] or row['raw'] != raw
                                or (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino)):
                            raise ValueError('Manual writer claim changed; preserve evidence')
                        finished_at = number(now())
                        if finished_at < claim['started_at']:
                            raise ValueError('Manual writer clock moved backwards')
                        writers.exclusive(writer_id + '.complete.json', disk.encode(dict(
                            schema='ag-manual-writer-complete/1', writer_id=writer_id,
                            claim_sha256=sha256(raw).hexdigest(), finished_at=finished_at)))
    finally:
        if writerfd is not None:
            os.close(writerfd)


def _manual_action(action, attempt_ids):
    if action not in ('prepare', 'submit', 'fetch', 'cancel', 'status', 'snapshot', 'facts'):
        raise ValueError('Invalid manual writer action')
    if not isinstance(attempt_ids, list) or any(not isinstance(value, str) for value in attempt_ids):
        raise ValueError('Manual writer Attempt IDs must be a list')
    if len(set(attempt_ids)) != len(attempt_ids):
        raise ValueError('Manual writer Attempt IDs must be unique')
    for value in attempt_ids:
        study.identifier(value)


def _writer_directory_matches(claim, raw, root, identity, pbs_dirs):
    if pbs_dirs is not None:
        source = pbs_dirs.writer_path(identity, claim['writer_id'] + '.claim.json')
        return pbs_dirs.matches(root, claim, raw, source)
    return all(type(claim[key]) is type(value) and claim[key] == value for key, value in identity.items())


def _manual_writer_records(store, root, identity, *, allow_stale=False, pbs_dirs=None, diagnostic_only=False,
                           remount_eligible=None, filenames=None, inspect_origins=False):
    """Validate writer evidence. The lock-free diagnostic refuses every unfinished writer."""
    from ag.autonomy_submission import _read_file, _remount_binding
    if store is None:
        return {}
    records = {}
    remount_allowed = None
    for filename in os.listdir(store.fd) if filenames is None else filenames:
        match = re.fullmatch(r'([0-9a-f]{32})\.(claim|complete|release)\.json', filename)
        if not match:
            raise ValueError('Unknown manual writer evidence; preserve files for inspection')
        raw = (_read_file(pbs_dirs.writer_path(identity, filename)) if pbs_dirs is not None else store.read(filename))
        value = disk.decode(raw)
        if not isinstance(value, dict) or disk.encode(value) != raw:
            raise ValueError('Damaged manual writer evidence; preserve files for inspection')
        writer_id, kind = match.groups()
        if value.get('writer_id') != writer_id:
            raise ValueError('Manual writer identity mismatch')
        row = records.setdefault(writer_id, {})
        row[kind] = value
        if kind == 'claim':
            row['raw'] = raw
    for writer_id, row in records.items():
        claim = row.get('claim')
        fields = {'schema', 'writer_id', 'study_path', 'started_at', *identity}
        if claim and claim.get('schema') == 'ag-manual-writer/2':
            fields |= {'action', 'attempt_ids'}
        if (not claim or set(claim) != fields
                or claim['schema'] not in ('ag-manual-writer/1', 'ag-manual-writer/2') or claim['study_path'] != str(root)):
            raise ValueError('Manual writer study binding changed or claim is missing')
        remounted = not _writer_directory_matches(claim, row['raw'], root, identity, pbs_dirs)
        if remounted and (pbs_dirs is not None or remount_eligible is None or 'complete' not in row
                          or type(claim['study_device']) is not int or claim['study_device'] == identity['study_device']
                          or type(claim['study_inode']) is not int or claim['study_inode'] != identity['study_inode']
                          or claim['study_key'] != identity['study_key']):
            raise ValueError('Manual writer study binding changed or claim is missing')
        if remounted:
            if remount_allowed is None:
                remount_allowed = remount_eligible()
            if not remount_allowed:
                raise ValueError('Manual writer study binding changed or claim is missing')
        if claim['schema'] == 'ag-manual-writer/2':
            _manual_action(claim['action'], claim['attempt_ids'])
        number(claim['started_at'])
        completion = row.get('complete')
        release = row.get('release')
        if completion is not None and release is not None:
            raise ValueError('Manual writer has conflicting completion and release evidence')
        if completion is not None:
            if (set(completion) != {'schema', 'writer_id', 'claim_sha256', 'finished_at'}
                    or completion['schema'] != 'ag-manual-writer-complete/1'
                    or completion['claim_sha256'] != sha256(row['raw']).hexdigest()
                    or number(completion['finished_at']) < claim['started_at']):
                raise ValueError('Manual writer completion does not match its claim')
            row['state'] = 'completed'
            if remounted:
                binding = _remount_binding(store, writer_id + '.claim.json', row['raw'], root, identity)
                if binding is None and inspect_origins:
                    row['state'] = 'origin_unverified'
                elif binding is not True:
                    raise ValueError('Manual writer lacks a valid original directory seal')
        elif release is not None:
            if (set(release) != {'schema', 'writer_id', 'claim_sha256', 'released_at', 'quote'}
                    or release['schema'] != 'ag-manual-writer-release/1'
                    or release['claim_sha256'] != sha256(row['raw']).hexdigest()
                    or number(release['released_at']) < claim['started_at']):
                raise ValueError('Manual writer release does not match its claim')
            text(release['quote'], 'Verbatim human writer release confirmation')
            row['state'] = 'released'
        elif diagnostic_only:
            raise ValueError('Manual writer has no completion or release; read-only audit cannot establish lock ownership')
        else:
            fd = store.open(writer_id + '.claim.json', os.O_RDONLY)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    row['state'] = 'active'
                else:
                    row['state'] = 'stale'
                    if not allow_stale:
                        raise ValueError('Unfinished manual writer has no live owner; inspect manual-writers and explicitly release-writer')
            finally:
                os.close(fd)
        row['complete'] = completion
        row['release'] = release
        row['closed'] = row['state'] in ('completed', 'released')
    return records


def _writer_history(root, identity, *, inspect_only=False):
    """Check prior registrations without authorizing a new manual operation."""
    from ag.autonomy_submission import _writer_group_stamp, study_identity
    with disk.manual_writers(identity['study_key']) as store:
        if store is None:
            return {}
        before = _writer_group_stamp(store.fd)
        # No target scheduler here. Every drifted claim still needs its own
        # completion and seal. Only the read-only listing can show unknowns.
        rows = _manual_writer_records(store, root, identity, remount_eligible=lambda: True,
                                      allow_stale=inspect_only, inspect_origins=inspect_only,
                                      filenames=[name for name, _ in before[1]])
        with disk.manual_writers(identity['study_key']) as current:
            if (current is None or _writer_group_stamp(current.fd) != before
                    or study_identity(root) != identity):
                raise ValueError('Manual writer evidence changed during inspection')
        return rows


def _require_no_manual_writer(cfg, name):
    """Check legacy occupancy while holding the operation lock."""
    from ag.autonomy_submission import study_identity
    root = study.locate(cfg, name)
    identity = study_identity(root)
    if any(not row['closed'] for row in _writer_history(root, identity).values()):
        raise ValueError('An in-flight manual writer excludes autonomous progression')


def manual_writers(cfg, name):
    """Read exact manual writer evidence; never initialize or repair records."""
    from ag.autonomy_submission import machine_lock, study_identity
    root = study.locate(cfg, name)
    identity = study_identity(root)
    result = dict(study_key=identity['study_key'], writers=[])
    with ExitStack() as stack:
        try:
            stack.enter_context(machine_lock(create=False))
        except FileNotFoundError:
            if os.path.lexists(Path.home() / '.config' / 'ag' / 'manual-writers'):
                raise ValueError('Manual writer evidence exists but its machine mutex is missing')
            return result
        records = _writer_history(root, identity, inspect_only=True)
        for writer_id, row in sorted(records.items()):
            claim = row['claim']
            item = dict(writer_id=writer_id, state=row['state'], claim_sha256=sha256(row['raw']).hexdigest(),
                        action=claim.get('action'), attempt_ids=claim.get('attempt_ids', []),
                        started_at=claim['started_at'])
            if row['complete']:
                item['finished_at'] = row['complete']['finished_at']
            if row['release']:
                item.update(released_at=row['release']['released_at'], quote=row['release']['quote'])
            result['writers'].append(item)
    return result


def release_writer(cfg, name, writer_id, quote):
    """Close one abandoned manual claim, never an Attempt or job reservation."""
    from ag.autonomy_submission import machine_lock, study_identity
    if not isinstance(writer_id, str) or not re.fullmatch('[0-9a-f]{32}', writer_id):
        raise ValueError('Exact manual writer ID is required')
    text(quote, 'Verbatim human writer release confirmation')
    with locks.study_operations([study.locate(cfg, name)]), machine_lock(create=False):
        root = study.locate(cfg, name)
        identity = study_identity(root)
        with disk.manual_writers(identity['study_key']) as store:
            records = _manual_writer_records(store, root, identity, allow_stale=True)
            row = records.get(writer_id)
            if row is None:
                raise ValueError('Exact manual writer claim not found')
            if row['state'] != 'stale':
                raise ValueError('Only a stale manual writer without a live claim lock can be released')
            fd = store.open(writer_id + '.claim.json', os.O_RDONLY)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise ValueError('Active manual writer cannot be released') from exc
                raw = store.read(writer_id + '.claim.json')
                named = os.stat(writer_id + '.claim.json', dir_fd=store.fd, follow_symlinks=False)
                held = os.fstat(fd)
                if raw != row['raw'] or (named.st_dev, named.st_ino) != (held.st_dev, held.st_ino):
                    raise ValueError('Manual writer claim changed during release')
                at = number(now())
                if at < row['claim']['started_at']:
                    raise ValueError('Manual writer clock moved backwards')
                value = dict(schema='ag-manual-writer-release/1', writer_id=writer_id,
                             claim_sha256=sha256(raw).hexdigest(), released_at=at, quote=quote)
                store.exclusive(writer_id + '.release.json', disk.encode(value))
            finally:
                os.close(fd)
    return dict(writer_id=writer_id, study_key=identity['study_key'], state='released',
                claim_sha256=value['claim_sha256'], scope='Manual writer registration only',
                effect='Does not resume the round, alter Attempts or UNKNOWN, release job reservations, or permit resubmission')


@contextmanager
def action_guard(cfg, name, run_id, token, *, action, plan_sha256):
    """Hold only across a short local claim/decision, NEVER remote IO.

    A returned snapshot is not a permit. Future integrations must re-enter at
    each action boundary and reconcile immutable Attempt evidence separately.
    Pause and takeover serialize with this guard; they never wait for a run.
    Do not nest another autonomy API here (it would acquire a second flock).
    """
    with disk.locked(cfg, name, write=True) as store:
        snapshot, _ = load(store)
        current_versions = versions()
        at = now()
        if not isinstance(plan_sha256, str) or not re.fullmatch('[0-9a-f]{64}', plan_sha256):
            raise ValueError('Expected immutable plan SHA-256 is required')
        if at < snapshot['state']['updated_at']:
            raise ValueError('Autonomy clock moved backwards')
        eligible(snapshot['state'], run_id, sha256(token.encode()).hexdigest(),
                 current_versions, at, action, plan_sha256)
        store.verify_lock()
        yield public(snapshot)


@contextmanager
def manual_publication_guard(cfg, name, *, cancel=False):
    """Serialize local manual publication with autonomous observers.

    Cancel retains the machine transaction and Mac confirmation. Neither
    the confirmation dialog nor remote IO belongs inside this transaction.
    """
    from ag.autonomy_submission import machine_lock
    with locks.study_operation(cfg, name) as root, (machine_lock() if cancel else nullcontext()):
        directory = study.local_path(root, root / 'autonomy')
        with disk.locked(cfg, name, write=True) if os.path.lexists(directory) else nullcontext() as store:
            snapshot = load(store)[0] if store else None
            if store:
                store.verify_lock()
            yield deepcopy(snapshot['state']) if snapshot else None
            if store:
                store.verify_lock()


@contextmanager
def observation_publication_guard(cfg, name, run_id, token, *, action, plan_sha256,
                                  expected_source=None):
    """Fence final local publication only; network and parsing stay outside.

    Plan expiry permits observation of existing work, but current ownership,
    confirmation, tool versions and the 60-minute wake limit still apply.
    Errors raised by the publication body retain their original type.
    """
    from ag.autonomy_submission import machine_lock
    with ExitStack() as stack:
        try:
            if action not in READ_ACTIONS:
                raise ValueError('Observation publication accepts read actions only')
            text(token, 'Observation owner token')
            _sha256(plan_sha256, 'Expected immutable plan')
            # A missing registration is not a first-use operation.
            from ag.autonomy_submission import _machine_directory
            with _machine_directory() as directory:
                os.close(directory.open('autonomy-submit.lock', os.O_RDONLY))
            stack.enter_context(locks.study_operation(cfg, name))
            stack.enter_context(machine_lock(create=False))
            store = stack.enter_context(disk.locked(cfg, name, write=True))
            snapshot, _ = load(store)
            current_versions = versions()
            at = number(now())
            if at < snapshot['state']['updated_at']:
                raise ValueError('Autonomy clock moved backwards')
            eligible(snapshot['state'], run_id, sha256(token.encode()).hexdigest(), current_versions,
                     at, action, plan_sha256)
            if expected_source is not None and expected_source != (
                    snapshot['seq'], snapshot['journal_sha256']):
                raise ValueError('Autonomy source changed before publication')
            store.verify_lock()
        except (ValueError, OSError) as exc:
            raise PublicationRefused(str(exc)) from exc
        yield deepcopy(snapshot['state'])


def check(cfg, name, run_id, token, *, action, plan_sha256):
    with action_guard(cfg, name, run_id, token, action=action, plan_sha256=plan_sha256) as result:
        return dict(result, eligible_now=True, action=action)


def input_json(value):
    path = Path(value).absolute()
    fd = disk.directory(path.parent)
    try:
        return disk.decode(disk.Store(fd).read(path.name))
    finally:
        os.close(fd)


def run(args):
    cfg, name, op = args.config, args.study, args.action
    if op == 'init':
        result = initialize(cfg, name)
    elif op == 'plan':
        result = create_plan(cfg, name, input_json(args.input))
    elif op == 'confirm':
        result = confirm(cfg, name, args.plan, args.sha256, args.quote)
    elif op == 'begin':
        result = begin(cfg, name, args.plan, args.quote)
    elif op == 'start':
        result = start(cfg, name, args.plan, args.owner, takeover_reason=args.takeover_reason,
                       recover=args.recover, observe_only=args.observe_only, holder_pid=args.holder_pid)
    elif op == 'link-recheck':
        result = link_recheck(cfg, name, args.run, args.token, plan_sha256=args.plan_sha256)
    elif op == 'pause':
        result = pause(cfg, name, args.reason)
    elif op == 'status':
        result = status(cfg, name)
    elif op == 'publish-study':
        result = study.publish_autonomy_summary(cfg, name, run_id=args.run,
            token=args.token, plan_sha256=args.plan_sha256)
    elif op == 'manual-writers':
        result = manual_writers(cfg, name)
    elif op == 'release-writer':
        result = release_writer(cfg, name, args.writer_id, args.quote)
    elif op in ('reroute', 'reroute-sweep'):
        from ag import cancel
        from ag.config import load_config
        context = dict(study_id=name, run_id=args.run, token=args.token, plan_sha256=args.plan_sha256,
                       policy_name=args.policy)
        result = cancel.reroute_queue(load_config(), name, context, source_id=getattr(args, 'attempt', None))
    elif op == 'reconcile-unknown':
        from ag.config import load_config
        result = reconcile_unknown(load_config(), name, args.attempt, args.run, args.token, args.plan_sha256)
    elif op == 'resolve-attempt':
        result = resolve_attempt(cfg, name, args.attempt, args.quote)
    elif op == 'scientific-review':
        from ag import attempt, autonomy_submission
        path = attempt.find(cfg, args.attempt)
        if path.parent.parent.name != name:
            raise ValueError('Scientific review Attempt belongs to another study')
        result = autonomy_submission.write_scientific_review(cfg, path, run_id=args.run,
            token=args.token, plan_sha256=args.plan_sha256, object_id=args.object_id,
            outcome=args.outcome, reason=args.reason, mode_review=args.mode_review)
    elif op == 'check':
        result = check(cfg, name, args.run, args.token, action=args.for_action, plan_sha256=args.sha256)
    elif op == 'recover' and args.early:
        if args.run is not None or args.token is not None:
            raise ValueError('Early recovery does not accept a run ID or lease token')
        result = recover_early(cfg, name, args.reason, confirm_process_stopped=args.confirm_process_stopped)
    else:
        if op == 'recover' and args.confirm_process_stopped:
            raise ValueError('--confirm-process-stopped requires --early')
        fields = {}
        if op in ('resume', 'finish', 'end', 'recover'):
            fields['reason'] = args.reason
            if op == 'end':
                fields['round_id'] = args.round
        elif op == 'update':
            fields = input_json(args.input)
            if not isinstance(fields, dict) or set(fields) != {'summary', 'pending', 'objects'}:
                raise ValueError('Update input must contain only summary, pending and objects')
        else:
            fields = {k: getattr(args, k) for k in ('kind', 'request_id', 'object_id', 'failure_class', 'evidence')}
        result = change(cfg, name, op, args.run, args.token, **fields)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _run_reservation_audit(args):
    from ag.config import load_config
    from ag.autonomy_submission import audit_reservations
    configuration_error = None
    try:
        cfg = load_config()
    except (ValueError, OSError, KeyError):
        cfg = None
        configuration_error = 'Cannot read complete local configuration; configured studies coverage is unknown'
    options = {'pbs_cluster': args.cluster} if args.cluster is not None else {}
    result = audit_reservations(cfg, configuration_error=configuration_error, **options)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['ok'] else 1


def register(subparsers):
    p = subparsers.add_parser('autonomy', help='Plan, lease, journal, read-only UNKNOWN reconciliation and opt-in queue rerouting')
    children = p.add_subparsers(dest='action', required=True)
    audit = children.add_parser('audit-reservations', help='Read-only full local reservation health check; never authorizes actions')
    audit.set_defaults(func=_run_reservation_audit)
    audit.add_argument('--cluster', help='Check the strict local reservation inputs for this configured PBS entry')
    audit.add_argument('--json', action='store_true', help='JSON output (also the default)')
    for op in ('init', 'plan', 'confirm', 'begin', 'start', 'pause', 'resume', 'finish', 'end', 'update', 'count', 'recover', 'status', 'check', 'manual-writers', 'release-writer', 'resolve-attempt', 'scientific-review', 'publish-study', 'link-recheck', 'reconcile-unknown', 'reroute', 'reroute-sweep'):
        child = children.add_parser(op)
        child.set_defaults(func=run)
        child.add_argument('--study', required=True)
        child.add_argument('--json', action='store_true', help='JSON output (also the default)')
        if op in ('plan', 'update'):
            child.add_argument('--input', required=True, help='Local JSON input file')
        if op in ('confirm', 'begin', 'start'):
            child.add_argument('--plan', required=True)
        if op in ('confirm', 'check'):
            child.add_argument('--sha256', required=True, help='Expected immutable plan SHA-256')
        if op in ('confirm', 'begin'):
            child.add_argument('--quote', required=True, help=(
                'Verbatim human confirmation of a NEW authorization round and budget; NOT submission approval'
                if op == 'begin' else 'Verbatim human plan confirmation; NOT submission approval'))
        if op == 'release-writer':
            child.add_argument('--writer-id', required=True, help='Exact stale manual writer ID from manual-writers')
            child.add_argument('--quote', required=True, help=(
                'Verbatim human confirmation to release ONLY this abandoned writer registration; '
                'does not resume autonomy or change job reservations, UNKNOWN or single-submit protection'))
        if op == 'resolve-attempt':
            child.add_argument('--attempt', required=True, help='Exact consumed cancelled/UNKNOWN Attempt')
            child.add_argument('--quote', required=True, help=(
                'Verbatim human resolution based on fresh formal observations; '
                'does not resume autonomy, authorize submission or permit reuse of this Attempt'))
        if op == 'scientific-review':
            child.add_argument('--attempt', required=True)
            child.add_argument('--run', required=True)
            child.add_argument('--token', required=True)
            child.add_argument('--plan-sha256', required=True)
            child.add_argument('--object-id', required=True)
            child.add_argument('--outcome', choices=('ts_zero_imaginary', 'ts_wrong_mode'), required=True)
            child.add_argument('--reason', required=True, help='Scientific reasoning, pending human confirmation')
            child.add_argument('--mode-review', help='Existing source-bound mode review report; required for wrong direction')
        if op in ('reroute', 'reroute-sweep'):
            child.add_argument('--policy', required=True, help='Plan-bound reroute rule')
        if op in ('reroute', 'reconcile-unknown'):
            child.add_argument('--attempt', required=True)
        if op in ('publish-study', 'link-recheck', 'reconcile-unknown', 'reroute', 'reroute-sweep'):
            child.add_argument('--run', required=True)
            child.add_argument('--token', required=True)
            child.add_argument('--plan-sha256', required=True)
        if op == 'start':
            child.add_argument('--owner', required=True, help='Session identity')
            child.add_argument('--holder-pid', type=int, help='Local outer session PID, recorded with its start time')
            child.add_argument('--observe-only', action='store_true', help=(
                'Acquire a lease only for observing, fetching and organizing the current plan; '
                'plan expiry is allowed, but confirmation, versions and lease limits still apply'))
            child.add_argument('--takeover-reason', help='Explicit reason to take over an expired lease')
            child.add_argument('--recover', action='store_true', help='Replay a verified stale snapshot during expired takeover')
        if op in ('pause', 'resume', 'finish', 'end', 'recover'):
            child.add_argument('--reason', required=True)
        if op == 'recover':
            child.add_argument('--early', action='store_true', help='Recover a paused lease before the normal expiry')
            child.add_argument('--confirm-process-stopped', action='store_true',
                               help='Confirm the holder stopped when an old lease has no recorded PID')
        if op == 'end':
            child.add_argument('--round', required=True, help='Expected authorization round ID; stale end requests are rejected')
        if op in ('resume', 'finish', 'end', 'update', 'count', 'recover', 'check'):
            child.add_argument('--run', required=op not in ('recover', 'end'))
            child.add_argument('--token', required=op not in ('recover', 'end'))
        if op == 'check':
            child.add_argument('--for-action', choices=ACTIONS, required=True)
        if op == 'count':
            child.add_argument('--kind', choices=COUNTERS, required=True)
            for field in ('request-id', 'object-id', 'failure-class', 'evidence'):
                child.add_argument('--' + field, required=True)
