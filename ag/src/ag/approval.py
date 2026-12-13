"""Local authorization for submission and exact-job cancellation.

Explicit records fail closed so an expired, changed or partly mismatched batch
cannot silently fall back to a dialog. O_EXCL consumption survives interruption.
The human origin of a quote is the caller's responsibility, not inferred here.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import fcntl
import json
import math
import os
import re
import stat
from uuid import uuid4

from ag import attempt, journal, state, study
from ag.config import cluster_name
from ag.locks import submission_lock


ACTIVE_CANCEL_STATES = ('submitted', 'running', 'stalled')
CANCEL_APPROVAL_SCHEMA = 'ag-cancel-approval/1'
RANGE_APPROVAL_SCHEMA = 'ag-approval/2'


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError('Authorization time must be an ISO timestamp with timezone')
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError('Invalid authorization timestamp') from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError('Authorization timestamp requires a timezone')
    return parsed


def walltime_seconds(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{2,4}:[0-5]\d:[0-5]\d', value):
        raise ValueError('Authorization walltime must be positive HH:MM:SS')
    hours, minutes, seconds = map(int, value.split(':'))
    total = hours * 3600 + minutes * 60 + seconds
    if not total:
        raise ValueError('Authorization walltime must be positive HH:MM:SS')
    return total


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def exclusive_write(root, path, data):
    target = study.local_path(root, path)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    directory = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode()


def entry(manifest):
    return dict(attempt_id=manifest['attempt_id'], bundle_sha256=manifest['bundle_sha256'],
                cluster=manifest.get('cluster', 'default'), cores=manifest['cores'])


def _validate_window(value, now):
    created, expires = timestamp(value['created_at']), timestamp(value['expires_at'])
    if not created <= now < expires or not timedelta(0) < expires - created <= timedelta(hours=24):
        raise ValueError('Approval expired or invalid validity period (maximum 24 hours)')


def validate_record(value, approval_id, *, now=None):
    now = now or datetime.now(timezone.utc)
    keys = {'schema', 'id', 'created_at', 'expires_at', 'quote', 'study_id',
            'attempts', 'total_cores', 'used'}
    if isinstance(value, dict) and (value.get('schema') == CANCEL_APPROVAL_SCHEMA or value.get('action') == 'cancel'):
        raise ValueError('Cancel approval cannot authorize submission')
    if isinstance(value, dict) and value.get('schema') == RANGE_APPROVAL_SCHEMA:
        return _validate_range(value, approval_id, now)
    if not isinstance(value, dict) or set(value) != keys or value['schema'] != 'ag-approval/1':
        raise ValueError('Invalid approval record format')
    if value['id'] != study.identifier(approval_id) or value['used'] is not None:
        raise ValueError('Approval identity mismatch or already used')
    study.identifier(value['study_id'])
    if not isinstance(value['quote'], str) or not value['quote'].strip():
        raise ValueError('Approval quote must not be empty')
    _validate_window(value, now)
    entries = value['attempts']
    if not isinstance(entries, list) or not entries:
        raise ValueError('Approval requires Attempts')
    ids = set()
    for item in entries:
        if not isinstance(item, dict) or set(item) != {'attempt_id', 'bundle_sha256', 'cluster', 'cores'}:
            raise ValueError('Invalid approval Attempt format')
        study.identifier(item['attempt_id'])
        cluster_name(item['cluster'])
        if (item['attempt_id'] in ids or type(item['cores']) is not int or item['cores'] < 1
                or not isinstance(item['bundle_sha256'], str)
                or not re.fullmatch(r'[0-9a-f]{64}', item['bundle_sha256'])):
            raise ValueError('Invalid approval Attempt identity, cores or hash')
        ids.add(item['attempt_id'])
    if type(value['total_cores']) is not int or value['total_cores'] != sum(i['cores'] for i in entries):
        raise ValueError('Invalid approval total_cores')
    return value


def _validate_range(value, approval_id, now):
    from ag.node_targeting import node_name
    from ag.render import declaration

    required = {'schema', 'id', 'created_at', 'expires_at', 'quote', 'study_id', 'clusters',
                'templates', 'max_cores_per_job', 'max_walltime', 'max_attempts', 'allow_relaxed'}
    if set(value) - {'allowed_nodes'} != required or value['id'] != study.identifier(approval_id):
        raise ValueError('Invalid range approval fields or ID')
    study.identifier(value['study_id'])
    if not isinstance(value['quote'], str) or not value['quote'].strip():
        raise ValueError('Approval quote must not be empty')
    _validate_window(value, now)
    for field, validate in (('clusters', cluster_name), ('templates', declaration)):
        names = value[field]
        if (not isinstance(names, list) or not names or any(not isinstance(name, str) for name in names)
                or len(names) != len(set(names))):
            raise ValueError(f'Range approval {field} requires nonempty unique names')
        for name in names:
            validate(name)
    for field in ('max_cores_per_job', 'max_attempts'):
        if type(value[field]) is not int or value[field] < 1:
            raise ValueError(f'Range approval {field} must be a positive integer')
    walltime_seconds(value['max_walltime'])
    if type(value['allow_relaxed']) is not bool:
        raise ValueError('Range approval allow_relaxed must be boolean')
    nodes = value.get('allowed_nodes', {})
    if not isinstance(nodes, dict) or not nodes.keys() <= set(value['clusters']):
        raise ValueError('Range approval allowed_nodes must map listed clusters to node lists')
    for names in nodes.values():
        if not isinstance(names, list) or not names or len({node_name(n) for n in names}) != len(names):
            raise ValueError('Range approval requires nonempty unique node names per cluster')
    return value


def _validate_request(quote, hours):
    if not isinstance(quote, str) or not quote.strip():
        raise ValueError('Approval quote must not be empty; preserve the human words verbatim')
    if type(hours) not in (int, float) or not math.isfinite(hours) or not 0 < hours <= 24:
        raise ValueError('Approval hours must be positive and at most 24')


def create(cfg, study_name, ids, quote, hours=24):
    _validate_request(quote, hours)
    if not ids or len(ids) != len(set(ids)):
        raise ValueError('Expected unique Attempt IDs')
    root = study.locate(cfg, study_name)
    with submission_lock(cfg):
        entries = []
        for id_ in ids:
            path = attempt.find(cfg, id_)
            if path.parent.parent != root:
                raise ValueError('All approved Attempts must belong to the requested study')
            if state.read(path)['state'] != 'prepared' or (path / '.submit-claim').exists():
                raise ValueError('Only unconsumed prepared Attempts can be approved')
            entries.append(entry(attempt.read_manifest(path)))
        now = datetime.now(timezone.utc)
        value = dict(schema='ag-approval/1', id='approval-' + uuid4().hex,
                     created_at=now.isoformat(), expires_at=(now + timedelta(hours=hours)).isoformat(),
                     quote=quote, study_id=root.name, attempts=entries,
                     total_cores=sum(e['cores'] for e in entries), used=None)
        validate_record(value, value['id'], now=now)
        directory = study.local_path(root, root / 'approvals')
        directory.mkdir(exist_ok=True)
        exclusive_write(root, directory / (value['id'] + '.json'), json_bytes(value))
        journal.append(root, 'approve', detail={'approval_id': value['id'], 'quote': quote,
                                              'attempts': ids, 'record_sha256': digest(value)})
    return value


def create_range(cfg, study_name, quote, *, clusters, templates, max_cores_per_job, max_walltime,
                 max_attempts, allowed_nodes=None, allow_relaxed=False, hours=24):
    _validate_request(quote, hours)
    root = study.locate(cfg, study_name)
    if not (study.local_path(root, root / 'study.md').is_file()
            and study.local_path(root, root / 'attempts').is_dir()):
        raise ValueError('Range approval requires an existing study')
    now = datetime.now(timezone.utc)
    value = dict(schema=RANGE_APPROVAL_SCHEMA, id='range-approval-' + uuid4().hex,
                 study_id=root.name, quote=quote, created_at=now.isoformat(),
                 expires_at=(now + timedelta(hours=hours)).isoformat(), clusters=clusters,
                 templates=templates, max_cores_per_job=max_cores_per_job, max_walltime=max_walltime,
                 max_attempts=max_attempts, allow_relaxed=allow_relaxed)
    if allowed_nodes is not None:
        value['allowed_nodes'] = allowed_nodes
    validate_record(value, value['id'], now=now)
    if not set(clusters) <= set(cfg.get('clusters', {'default': cfg})):
        raise ValueError('Range approval includes an unconfigured cluster')
    directory = study.local_path(root, root / 'approvals')
    directory.mkdir(exist_ok=True)
    _range_directory(root, value['id']).mkdir(mode=0o700)
    exclusive_write(root, directory / (value['id'] + '.json'), json_bytes(value))
    journal.append(root, 'approve', detail={'approval_id': value['id'], 'quote': quote,
                                          'schema': value['schema'], 'record_sha256': digest(value)})
    return value


def _range_directory(root, approval_id):
    return study.local_path(root, root / 'approvals' / (approval_id + '.consumed'))


def _check_range_capacity(root, value, prepared):
    used = set()
    for item in _range_directory(root, value['id']).iterdir():
        if item.suffix != '.json' or not stat.S_ISREG(item.lstat().st_mode):
            raise ValueError('Invalid range approval consumption entry')
        used.add(study.identifier(item.stem))
    ids = {m['attempt_id'] for _, m, _ in prepared}
    if used & ids:
        raise ValueError('Range approval already consumed for this Attempt')
    if len(used) + len(ids) > value['max_attempts']:
        raise ValueError('Range approval max_attempts exceeded')


def _read_unconsumed(root, approval_id):
    study.identifier(approval_id)
    path = study.local_path(root, root / 'approvals' / (approval_id + '.json'))
    marker = study.local_path(root, path.with_suffix('.used'))
    if marker.exists():
        raise ValueError('Approval already used')
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError('Approval record missing or unreadable') from exc


def read_record(root, approval_id):
    return validate_record(_read_unconsumed(root, approval_id), approval_id)


def check_record(root, value, prepared):
    if value['study_id'] != root.name:
        raise ValueError('Approval study mismatch')
    if value['schema'] == RANGE_APPROVAL_SCHEMA:
        for path, m, _ in prepared:
            if path.parent.parent != root or m['study_id'] != value['study_id']:
                raise ValueError('Range approval study mismatch')
            _check_limits(value, m, 'Range approval')
        _check_range_capacity(root, value, prepared)
        return
    entries = {i['attempt_id']: i for i in value['attempts']}
    for path, manifest, _ in prepared:
        if (path.parent.parent != root or manifest['study_id'] != value['study_id']
                or entries.get(manifest['attempt_id']) != entry(manifest)):
            raise ValueError('Approval Attempt, bundle SHA-256, cluster, cores or study mismatch')


def _check_limits(scope, manifest, label):
    cluster = manifest.get('cluster', 'default')
    for field, actual in (('templates', manifest['template']), ('clusters', cluster)):
        if actual not in scope[field]:
            raise ValueError(f'{label} does not include {actual!r} in {field}')
    if manifest['cores'] > scope['max_cores_per_job']:
        raise ValueError(f'{label} max_cores_per_job exceeded')
    if walltime_seconds(manifest['walltime']) > walltime_seconds(scope['max_walltime']):
        raise ValueError(f'{label} max_walltime exceeded')
    nodes = scope.get('allowed_nodes', {}).get(cluster, [])
    if 'node_target' in manifest or nodes:
        target = manifest.get('node_target', {}).get('name')
        if target not in nodes:
            raise ValueError(f'{label} requires an explicit target in allowed_nodes for {cluster!r}')
    if 'input_validation' in manifest and not scope.get('allow_relaxed', False):
        raise ValueError(f'{label} requires allow_relaxed = true for relaxed inputs')


def authorize(cfg, prepared, *, approval_id=None, policy_name=None):
    if approval_id is not None and policy_name is not None:
        raise ValueError('Choose either --approval or --policy')
    authorization = dict(method='dialog', approval_id=None, policy_name=None,
                         quote=None, rule_sha256=None)
    if approval_id is not None:
        root = prepared[0][0].parent.parent
        value = read_record(root, approval_id)
        check_record(root, value, prepared)
        authorization.update(method='approval', approval_id=approval_id, quote=value['quote'],
                             record_sha256=digest(value))
    elif policy_name is not None:
        from ag.config import validate_approval
        validate_approval(cfg)
        policy = cfg.get('approval', {}).get('policies', {}).get(policy_name)
        if policy is None:
            raise ValueError('Approval policy does not exist')
        for _, m, _ in prepared:
            if m['study_id'] not in policy['studies']:
                raise ValueError(f"Approval policy does not include {m['study_id']!r} in studies")
            _check_limits(policy, m, 'Approval policy')
        authorization.update(method='policy', policy_name=policy_name,
                             quote=policy['quote'], rule_sha256=digest(policy))
    return authorization


def consume(cfg, prepared, authorization):
    # Recheck expiry and the complete batch after inventory/summary generation;
    # no Attempt in a changed batch may reach remote writes.
    current = authorize(cfg, prepared, approval_id=authorization['approval_id'],
                        policy_name=authorization['policy_name'])
    if current != authorization:
        raise ValueError('Authorization changed before submission')
    if authorization['method'] == 'approval':
        root = prepared[0][0].parent.parent
        approval_id = authorization['approval_id']
        record = read_record(root, approval_id)
        if digest(record) != authorization['record_sha256']:
            raise ValueError('Authorization changed before submission')
        if record['schema'] == RANGE_APPROVAL_SCHEMA:
            # Leave unattempted batch members untouched. Each member will be
            # checked and consumed individually at the submission boundary.
            return True
        value = dict(schema='ag-approval-used/1', id=approval_id, used_at=journal.now(),
                     attempts=[m['attempt_id'] for _, m, _ in prepared],
                     record_sha256=authorization['record_sha256'])
        exclusive_write(root, root / 'approvals' / (approval_id + '.used'), json_bytes(value))
    return False


def consume_range(prepared, authorization):
    path, manifest, _ = prepared
    root = path.parent.parent
    approval_id = authorization['approval_id']
    record_path = study.local_path(root, root / 'approvals' / (study.identifier(approval_id) + '.json'))
    fd = os.open(record_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('Range approval record must be a regular file')
        # The immutable record inode is shared even when submit invocations
        # use separate config locks or choose different scheduler entries.
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not os.path.samestat(os.fstat(fd), record_path.lstat()):
            raise ValueError('Range approval record changed before consumption')
        record = validate_record(json.load(file), approval_id)
        if record['schema'] != RANGE_APPROVAL_SCHEMA or digest(record) != authorization['record_sha256']:
            raise ValueError('Authorization changed before submission')
        check_record(root, record, [prepared])
        used = dict(entry(manifest), schema='ag-approval-used/2', id=approval_id,
                    used_at=journal.now(), record_sha256=authorization['record_sha256'])
        exclusive_write(root, _range_directory(root, approval_id) / (path.name + '.json'), json_bytes(used))


def create_cancel(cfg, study_name, attempt_id, quote, hours=24):
    from ag.cancel import cancellation_target
    from ag.config import for_manifest

    _validate_request(quote, hours)
    root = study.locate(cfg, study_name)
    with submission_lock(cfg):
        path = attempt.find(cfg, attempt_id)
        if path.parent.parent != root:
            raise ValueError('The Attempt must belong to the requested study')
        manifest = attempt.read_manifest(path)
        for_manifest(cfg, manifest)
        _, binding, _, proof = cancellation_target(path, manifest, state.read(path))
        if proof is not None:
            binding['retry_after'] = proof['claim']
        now = datetime.now(timezone.utc)
        value = dict(binding, schema=CANCEL_APPROVAL_SCHEMA, action='cancel', id='cancel-approval-' + uuid4().hex,
                     created_at=now.isoformat(), expires_at=(now + timedelta(hours=hours)).isoformat(), quote=quote)
        _validate_window(value, now)
        directory = study.local_path(root, root / 'approvals')
        directory.mkdir(exist_ok=True)
        exclusive_write(root, directory / (value['id'] + '.json'), json_bytes(value))
        journal.append(root, 'approve_cancel', path.name, detail={
            'approval_id': value['id'], 'quote': quote, 'record_sha256': digest(value), **binding,
        })
    return value


def authorize_cancel(cfg, root, binding, canonical_state, *, approval_id=None, policy_name=None):
    if approval_id is not None and policy_name is not None:
        raise ValueError('Choose either --approval or --policy')
    if approval_id is not None:
        value = _read_unconsumed(root, approval_id)
        if not isinstance(value, dict) or value.get('schema') != CANCEL_APPROVAL_SCHEMA or value.get('action') != 'cancel':
            raise ValueError('Cancellation requires an ag-cancel-approval/1 record with action cancel')
        for field, expected in binding.items():
            if value.get(field) != expected:
                raise ValueError(f'Cancel approval {field} mismatch')
        keys = {'id', 'schema', 'action', 'quote', 'created_at', 'expires_at'}
        if value.keys() != keys | binding.keys() or value['id'] != approval_id:
            raise ValueError('Invalid cancel approval fields or ID')
        if not isinstance(value['quote'], str) or not value['quote'].strip():
            raise ValueError('Cancel approval quote must not be empty')
        _validate_window(value, datetime.now(timezone.utc))
        return dict(method='approval', approval_id=approval_id, quote=value['quote'], record_sha256=digest(value))
    if policy_name is not None:
        from ag.config import validate_cancel_policy
        policies = cfg.get('approval', {}).get('cancel_policies', {})
        if not isinstance(policies, dict):
            raise ValueError('Expected approval.cancel_policies table')
        if policy_name not in policies:
            raise ValueError('Cancel policy does not exist in approval.cancel_policies')
        policy = policies[policy_name]
        expires = validate_cancel_policy(policy)
        if expires is not None and expires <= datetime.now(timezone.utc):
            raise ValueError('Cancel policy expires_at has passed')
        for field, actual in (('studies', binding['study']), ('clusters', binding['cluster']),
                              ('allowed_states', canonical_state)):
            if actual not in policy[field]:
                raise ValueError(f'Cancel policy does not include {actual!r} in {field}')
        return dict(method='policy', policy_name=policy_name, quote=policy['quote'])
    return dict(method='dialog')


def consume_cancel(root, binding, authorization):
    if authorization['method'] != 'approval':
        return
    approval_id = authorization['approval_id']
    value = dict(schema='ag-cancel-approval-used/1', id=approval_id, used_at=journal.now(),
                 attempt_id=binding['attempt_id'], record_sha256=authorization['record_sha256'])
    try:
        exclusive_write(root, root / 'approvals' / (approval_id + '.used'), json_bytes(value))
    except FileExistsError as exc:
        raise ValueError('Approval already used') from exc


def archive(path, authorization, summary):
    value = dict(schema='ag-submission-summary/1', attempt_id=path.name,
                 manifest_sha256=sha256((path / 'manifest.json').read_bytes()).hexdigest(),
                 authorization=authorization, summary=summary)
    exclusive_write(path.parent.parent, path / 'submission-summary.json', json_bytes(value))
    journal.append(path.parent.parent, 'submit_authorization', path.name,
                   detail=dict(authorization, summary_file='submission-summary.json'))
