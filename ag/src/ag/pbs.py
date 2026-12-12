"""PBS node parsing for monitoring displays."""
from copy import deepcopy
import math
import re
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ag.remote import job_id as validate_job_id


KEX_NOTICE_DETAIL = 'OpenSSH reported a non-post-quantum key exchange during the PBS query'


def query_stderr_ok(result):
    """Only an exact notice identified before SSH redaction may accompany a successful query."""
    return result.returncode == 0 and (not result.stderr or getattr(result, 'openssh_kex_notice', False) is True)


def _slot_ranges(value):
    """Canonical disjoint ranges; keep PBS slot multiplicities without expansion."""
    intervals = []
    for part in value.split(','):
        weight = 1
        if re.fullmatch(r'\d+', part):
            start = end = int(part)
        elif re.fullmatch(r'\d+-\d+', part):
            start, end = map(int, part.split('-'))
            if end < start:
                raise ValueError('Unrecognized scheduler CPU slot')
        elif re.fullmatch(r'\d+\*[1-9]\d*', part):
            start, weight = map(int, part.split('*'))
            end = start  # Multiplicity applies to this slot, not a range.
        else:
            raise ValueError('Unrecognized scheduler CPU slot')
        intervals.append((start, end, weight))
    merged = []
    for start, end, weight in sorted(intervals):
        if merged and start <= merged[-1][1]:
            raise ValueError('Overlapping scheduler CPU slots')
        if merged and start == merged[-1][1] + 1 and weight == merged[-1][2]:
            start = merged.pop()[0]
        merged.append((start, end, weight))
    return merged


def slot_count(value):
    return sum((end - start + 1) * weight for start, end, weight in _slot_ranges(value))


def _slot_map(by_job, total):
    """Detect overlap across rows/jobs as well as within each job's allocation."""
    if not by_job:
        return {}
    all_slots = ','.join(part for parts in by_job.values() for part in parts)
    if _slot_ranges(all_slots)[-1][1] >= total:
        raise ValueError('Scheduler CPU slot outside node capacity')
    return {job: _slot_ranges(','.join(parts)) for job, parts in by_job.items()}


def ordinary_server_job(job_id, server):
    number, sep, suffix = job_id.partition('.')
    return bool(sep and suffix == server and re.fullmatch(r'0|[1-9][0-9]*', number))


def parse_nodes(text, jobs, *, notes=None, targeting=False, queue_server=None, account_user=None):
    records, current, key = [], None, None
    record_names = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        if not line[:1].isspace():
            current, key = {'name': line.strip()}, None
            if current['name'] in record_names:
                raise ValueError('Ambiguous duplicate PBS node identity')
            record_names.add(current['name'])
            records.append(current)
        elif current is not None and ' = ' in line:
            key, value = line.strip().split(' = ', 1)
            if key in current:
                raise ValueError('Duplicate node attribute')
            current[key] = value
        elif current is not None and key:
            current[key] += line.strip()
        else:
            raise ValueError('Unrecognized pbsnodes output')
    allocated, exec_slots, job_nodes = {}, {}, {}
    named_requests = set()
    exec_names = set()
    unlocated_jobs = False
    by_job = {job['job_id']: job for job in jobs if 'job_id' in job}
    own_ids = {key for key, job in by_job.items() if account_user is not None
               and job.get('Job_Owner', '').partition('@')[0] == account_user}
    def sequence(job_id):
        return job_id.partition('.')[0].partition('[')[0].lstrip('0') or '0'
    own_numbers = {sequence(job_id) for job_id in own_ids}
    ambiguous_numbers = {sequence(job_id) for job_id in by_job if queue_server is not None
                         and not ordinary_server_job(job_id, queue_server)}
    own_slots_consistent = True
    ambiguous_jobs = len(by_job) != len(jobs)
    for job in jobs:
        # Even completed rows can reveal a competing domain name; they still
        # contribute no CPU allocation or node job membership.
        exec_names.update(host.partition('/')[0] for host in
                          filter(None, job.get('exec_host', '').split('+')))
        if job.get('job_state') == 'C':
            continue
        if targeting:
            if (job.get('job_state') not in ('Q', 'H', 'W', 'T', 'R', 'E', 'S')
                    or not re.fullmatch(r'[A-Za-z0-9_.-]+(?:@[^@\s]+)?', job.get('Job_Owner', ''))):
                ambiguous_jobs = True
            for chunk in job.get('Resource_List.nodes', '').split('+'):
                named_requests.add(chunk.partition(':')[0])
        parts = job['exec_host'].split('+') if job.get('exec_host') else []
        if '' in parts:
            unlocated_jobs = True
        hosts = list(filter(None, parts))
        if job.get('job_state') in ('R', 'E', 'S') and not hosts:
            unlocated_jobs = True
        for host in hosts:
            name, sep, slot = host.partition('/')
            if not sep:
                raise ValueError('Unrecognized exec_host allocation')
            if name not in record_names:
                unlocated_jobs = True
                if job.get('job_id') in own_ids:
                    own_slots_consistent = False
            allocated[name] = allocated.get(name, 0) + slot_count(slot)
            exec_slots.setdefault(name, {}).setdefault(job.get('job_id'), []).append(slot)
            job_nodes.setdefault(job.get('job_id'), set()).add(name)
    # Only the Torque memory cross-node check may equate a short name and an
    # FQDN. Keep CPU allocations, job sets and targeting identities exact.
    name_groups = {}
    for name in record_names | exec_names:
        name_groups.setdefault(name.split('.', 1)[0], set()).add(name)
    memory_names, ambiguous_names = {}, set()
    for short, names in name_groups.items():
        if len(names & record_names) <= 1 and sum('.' in name for name in names) <= 1:
            memory_names.update((name, short) for name in names)
        else:
            ambiguous_names.update(names)
    nodes = []
    for record in records:
        cores = record.get('np', record.get('resources_available.ncpus', ''))
        if not cores.isdigit() or not record.get('state'):
            raise ValueError('Node lacks CPU capacity or state')
        used = allocated.get(record['name'], 0)
        visible = exec_slots.get(record['name'], {})
        job_ids = set(visible)
        listed = {}
        if 'jobs' in record:
            used = 0
            slots = []
            job_ids = set()
            for fragment in record['jobs'].split(','):
                slot, sep, job_id = fragment.strip().partition('/')
                slots.append(slot)
                if sep:
                    # Node slots can belong to array children; this is display
                    # parsing only and must not widen remote command arguments.
                    if not re.fullmatch(r'\d+\[\d+\](?:\.[A-Za-z0-9][A-Za-z0-9_.-]*)?', job_id):
                        validate_job_id(job_id)
                    job_ids.add(job_id)
                    allocation = ','.join(slots)
                    used += slot_count(allocation)
                    listed.setdefault(job_id, []).append(allocation)
                    slots = []
            if slots:
                raise ValueError('Unrecognized node allocation')
        record['_job_ids'] = job_ids
        for job_id in job_ids:
            job_nodes.setdefault(job_id, set()).add(record['name'])
        record['_cores_used'] = used
        # Preserve display precedence, but do not advertise room when the
        # exact-name node/jobs/assigned-CPU observations disagree.
        cpu_consistent = not unlocated_jobs and 0 <= used <= int(cores)
        issue = None
        if targeting and ambiguous_jobs:
            issue = 'ambiguous_jobs'
        try:
            placed = _slot_map(visible, int(cores))
            if 'jobs' in record:
                reported = _slot_map(listed, int(cores))
                if any(placed.get(job) != reported.get(job)
                       for job in own_ids & (placed.keys() | reported.keys())):
                    own_slots_consistent = False
                # A visible job placed elsewhere (including a completed row)
                # contradicts this node; only a genuinely absent ID is unseen.
                if (any(reported.get(job) != slots for job, slots in placed.items())
                        or (reported.keys() & by_job.keys()) != placed.keys()):
                    cpu_consistent = False
                elif reported.keys() - by_job.keys() and issue is None:
                    issue = 'unseen_node_jobs'
        except ValueError:
            cpu_consistent = False
        for field, expected in (('resources_available.ncpus', int(cores)),
                                ('resources_assigned.ncpus', used)):
            if field in record:
                value = record[field]
                cpu_consistent &= value.isdigit() and int(value) == expected
        if targeting and record['state'] in ('job-busy', 'job-exclusive') and not used:
            cpu_consistent = False
        if targeting and queue_server is not None:
            # The account query below returns full ordinary IDs from one PBS
            # server. An abbreviated ID or array must never disappear by alias.
            if any(not ordinary_server_job(job, queue_server) or sequence(job) in ambiguous_numbers
                   for job in job_ids):
                issue = 'ambiguous_jobs'
            if any(job not in own_ids and sequence(job) in own_numbers for job in job_ids):
                own_slots_consistent = False
        if not cpu_consistent:
            issue = 'conflicting_allocation'
            if own_ids & (job_ids | visible.keys()):
                own_slots_consistent = False
        # On a named node the exact slot map can establish physical usage
        # even though an unseen job's ownership still prevents admission.
        record['_capacity_cpu_consistent'] = cpu_consistent and (targeting or issue != 'unseen_node_jobs')
        if targeting:
            record['_targeting'] = dict(targeting_consistent=issue is None,
                                        node_slot_count_reported='jobs' in record or 'resources_assigned.ncpus' in record,
                                        targeting_reserved=record['name'] in named_requests, targeting_issue=issue)
    for record in records:
        status = dict(part.strip().split('=', 1) for part in record.get('status', '').split(',')
                      if '=' in part)
        total_raw = record.get('resources_available.mem', status.get('physmem'))
        total = memory_gb(total_raw)
        assigned = memory_gb(record.get('resources_assigned.mem'))
        total_bytes = memory_bytes(total_raw)
        assigned_bytes = memory_bytes(record.get('resources_assigned.mem'))
        known_bytes = None
        # Only Torque's status fallback uses job requests. PBS Pro keeps its
        # explicit assigned-memory field, including unknown/missing values.
        torque_requests = 'status' in record and 'resources_assigned.mem' not in record
        if torque_requests or (targeting and assigned_bytes is None):
            values, byte_values, reasons = [], [], set()
            for job_id in record['_job_ids']:
                job = by_job.get(job_id)
                if job is None:
                    reasons.add('已分配内存未知：节点作业号无法与作业记录精确对应')
                elif len({memory_names.get(name, name) for name in job_nodes[job_id]}) > 1:
                    if job_nodes[job_id] & ambiguous_names:
                        reasons.add('已分配内存未知：节点短名与完整名称的对应有歧义')
                    else:
                        reasons.add('已分配内存未知：节点上有跨多个节点的作业')
                else:
                    value = memory_gb(job.get('Resource_List.mem'))
                    if value is None:
                        reasons.add('已分配内存未知：节点上有作业未申请内存或申请值无法解析')
                    else:
                        values.append(value)
                        byte_values.append(memory_bytes(job.get('Resource_List.mem')))
            if torque_requests:
                assigned = None if reasons else round(sum(values), 1)
                assigned_bytes = (None if reasons or None in byte_values else sum(byte_values))
            if targeting and assigned_bytes is None:
                known_bytes = sum(n for n in byte_values if n is not None)
            if torque_requests and notes is not None:
                notes.extend(reason for reason in sorted(reasons) if reason not in notes)
        nodes.append(dict(name=record['name'], state=record['state'],
                          cores_total=int(record.get('np', record.get('resources_available.ncpus', ''))),
                          cores_used=record['_cores_used'], mem_total_gb=total,
                          mem_assigned_gb=assigned,
                          capacity_cpu_consistent=record['_capacity_cpu_consistent'],
                          mem_total_bytes=total_bytes, mem_assigned_bytes=assigned_bytes,
                          **({'mem_assigned_min_bytes': known_bytes} if known_bytes is not None else {}),
                          jobs=len(record['_job_ids']) if targeting or 'jobs' in record else None,
                          **({'own_slots_consistent': own_slots_consistent} if account_user is not None else {}),
                          **record.get('_targeting', {})))
    return nodes


def observe_empty_queue(site, nodes, queues, jobs):
    """Prove only the named queue's waiting requests; hidden runners may be elsewhere."""
    queue = site['queue']
    targets = [row for row in nodes if row['name'] in site['empty_only']]
    for row in targets:
        row['empty_only_waiters_checked'] = None
    matches = [q for q in queues if q['name'] == queue]
    if len(matches) != 1:
        return
    summary = matches[0]
    visible = [j for j in jobs if j.get('queue') == queue and j.get('job_state') != 'C']
    if len({j['job_id'] for j in visible}) != len(visible):
        return
    states = Counter(j.get('job_state') for j in visible)
    if (states.keys() - set('RQHWTSE') or states['Q'] != summary['queued']
            or states['R'] > summary['running']):
        return
    reported = summary.get('state_counts', {})
    if None in reported.values() or any(states[s] != reported[s] for s in ('H', 'W', 'T') if s in reported):
        return
    exiting = reported.get('E', states['E'])
    accounted = summary['running'] + exiting + sum(states[s] for s in 'QHWTS')
    if states['E'] > exiting or ('total' in summary and summary['total'] != accounted):
        return  # Unclassified non-running jobs could include a hidden named waiter.
    if 'total' not in summary and not {'H', 'W', 'T'} <= reported.keys():
        return

    named = set()
    for job in visible:
        if job['job_state'] not in ('Q', 'H', 'W', 'T'):
            continue
        request = job.get('Resource_List.nodes', '')
        if (not ordinary_server_job(job['job_id'], site['server'])
                or job.get('Resource_List.neednodes', request) != request
                or any(k in job for k in ('Resource_List.select', 'Resource_List.host'))):
            return
        for chunk in request.split('+'):
            match = re.fullmatch(r'([1-9][0-9]*|[A-Za-z][A-Za-z0-9_.-]*)(?::ppn=[1-9][0-9]*)?', chunk)
            if not match:
                return
            if not match[1].isdigit():
                named.add(match[1])
    for row in targets:
        if not any(n.partition('.')[0] == row['name'].partition('.')[0] for n in named):
            row['empty_only_waiters_checked'] = queue


def job_table_issue(nodes, queues, jobs):
    """Compare visible rows to independent PBS queue and placement observations."""
    if not isinstance(nodes, list) or not nodes or not isinstance(queues, list) or not queues:
        return 'PBS node or queue totals are missing'
    if any(not isinstance(n, dict) or n.get('targeting_consistent') is not True for n in nodes):
        return 'PBS node allocations and visible job details could not be reconciled'
    if not isinstance(jobs, list) or any(not isinstance(j, dict) for j in jobs):
        return 'PBS job details are missing'
    counts = Counter((j.get('queue'), j.get('state')) for j in jobs)
    totals = Counter(j.get('queue') for j in jobs)
    names = set()
    for queue in queues:
        if not isinstance(queue, dict):
            return 'PBS queue totals are missing'
        name = queue.get('name')
        if not isinstance(name, str) or name in names:
            return 'PBS queue identity is ambiguous'
        names.add(name)
        for key, visible in (('running', counts[name, 'R']), ('queued', counts[name, 'Q']),
                             ('total', totals[name])):
            if type(queue.get(key)) is not int or queue[key] != visible:
                return 'PBS queue totals and visible job details could not be reconciled'
    if totals.keys() - names:
        return 'PBS jobs reference an unobserved queue'
    return None


def memory_bytes(value):
    """Exact whole bytes for capacity; retain unknown/fractional bytes as None."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(b|kb|mb|gb|tb)', value.strip(), re.I)
    if match is None:
        return None
    with localcontext() as context:
        # Enough precision for the original decimal coefficient times 1024**4.
        context.prec = len(match[1]) + 16
        amount = Decimal(match[1]) * 1024 ** ('b', 'kb', 'mb', 'gb', 'tb').index(match[2].lower())
        if amount < Decimal('1e100') * 1024**3 and amount == amount.to_integral_value():
            return int(amount)
    return None


def memory_gb(value):
    """Scheduler memory uses binary units; unknown units are not zero."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(b|kb|mb|gb|tb)', value.strip(), re.I)
    if match is None:
        return None
    try:
        amount = Decimal(match[1]) * Decimal(1024) ** (('b', 'kb', 'mb', 'gb', 'tb').index(match[2].lower()) - 3)
        return float(round(amount, 1)) if amount.is_finite() and amount < Decimal('1e100') else None
    except InvalidOperation:
        return None


def duration_seconds(value):
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r'(?:(\d+)-)?(\d+):([0-5]\d):([0-5]\d)', value)
    if not match:
        return None
    days, hours, minutes, seconds = (int(v or 0) for v in match.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def timestamp(value, tz=None):
    """Return UTC text only when the scheduler timestamp is unambiguous."""
    return _timestamp(value, tz)[0]


def _timestamp(value, tz=None):
    """Never apply the local machine timezone to an unzoned scheduler date.

    PBS text dates require a configured scheduler timezone. Reject ambiguous or
    nonexistent local times rather than choosing a DST fold or shifting a gap.
    """
    if not isinstance(value, str):
        return None, None
    try:
        source = 'absolute'
        if re.fullmatch(r'\d{1,12}', value):
            stamp = datetime.fromtimestamp(int(value), timezone.utc)
        elif tz is not None and (match := re.fullmatch(
                r'([A-Za-z]{3}) ([A-Za-z]{3}) +([0-9]{1,2}) '
                r'([0-9]{2}):([0-9]{2}):([0-9]{2}) ([0-9]{4})', value)):
            # Fixed English tables: strptime's %a/%b depend on process locale.
            weekdays = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')
            months = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
                      'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
            weekday, month, day, hour, minute, second, year = match.groups()
            local = datetime(int(year), months.index(month) + 1, int(day),
                             int(hour), int(minute), int(second))
            if local.weekday() != weekdays.index(weekday):
                return None, None
            zone = ZoneInfo(tz) if isinstance(tz, str) else tz
            candidates = set()
            for fold in (0, 1):
                utc = local.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
                if utc.astimezone(zone).replace(tzinfo=None) == local:
                    candidates.add(utc)
            if len(candidates) != 1:
                return None, None
            stamp = candidates.pop()
            source = 'configured_timezone'
        else:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is None:
                return None, None
        return stamp.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), source
    except (ValueError, OverflowError, OSError, ZoneInfoNotFoundError):
        return None, None


def job_fields(job, sampled_at, tz=None, *, time_sources=None):
    """Display facts; optional time_sources stays internal to this observation."""
    running = job['job_state'] in ('R', 'E')
    cores = None
    nodes = None
    if running:
        hosts = job.get('exec_host', '').split('+')
        if all('/' in host for host in hosts):
            cores = sum(slot_count(host.split('/', 1)[1]) for host in hosts)
            names = dict.fromkeys(host.partition('/')[0] for host in hosts)
            names.pop('', None)
            if not any(re.search(r'\s', name) for name in names):
                nodes = list(names) or None
    elif job.get('Resource_List.nodes'):
        # Same node/ppn arithmetic as status.occupied; other users' arrays must
        # not change that function's stricter admission policy for our account.
        cores = 0
        for chunk in job['Resource_List.nodes'].split('+'):
            fields = chunk.split(':')
            count = int(fields[0]) if fields[0].isdigit() else 1
            ppn = [field[4:] for field in fields[1:] if field.startswith('ppn=')]
            if len(ppn) != 1 or not ppn[0].isdigit() or int(ppn[0]) < 1 or count < 1:
                raise ValueError('Unrecognized ppn resource request; cannot count cores')
            cores += count * int(ppn[0])
    start, start_source = next((value for key in ('start_time_epoch', 'start_time', 'stime')
                               if (value := _timestamp(job.get(key), tz))[0] is not None),
                              (None, None))
    queued, queue_source = _timestamp(job.get('qtime'), tz)
    if time_sources is not None:
        time_sources.update(start_time=start_source, qtime=queue_source)
    elapsed, source = None, None
    if start is not None:
        seconds = int((sampled_at - datetime.fromisoformat(start)).total_seconds())
        if seconds >= 0:
            elapsed, source = seconds, 'start_time'
    if elapsed is None:
        elapsed = duration_seconds(job.get('resources_used.walltime'))
        if elapsed is not None:
            source = 'walltime_used'
    return dict(cores=cores, cores_kind='allocated' if running else 'requested', nodes=nodes,
                mem_gb=memory_gb(job.get('Resource_List.mem')), start_time=start,
                qtime=queued, elapsed_seconds=elapsed, elapsed_source=source,
                walltime_limit_seconds=duration_seconds(job.get('Resource_List.walltime')))


def full_job_id(value):
    """Keep the server suffix so cancellation cannot select a same-number job.

    This is only the autonomous evidence requirement. The existing manual PBS
    validator continues to accept its historical unqualified job IDs.
    """
    value = validate_job_id(value)
    if '.' not in value:
        raise ValueError('PBS evidence requires a complete job ID with server suffix')
    return value


_EVIDENCE_VERSION = r'[0-9]+(?:\.[0-9]+){2,3}(?:[-+][A-Za-z0-9][A-Za-z0-9._+-]*)?'


KNOWN_SSH_PQ_WARNING = (
    '** WARNING: connection is not using a post-quantum key exchange algorithm.\n'
    '** This session may be vulnerable to "store now, decrypt later" attacks.\n'
    '** The server may need to be upgraded. See https://openssh.com/pq.html\n')


def split_known_ssh_warning(stderr):
    """Recognize only the saved exact SSH warning prefix; retain other text."""
    if not isinstance(stderr, str):
        raise ValueError('Expected original stderr text')
    if stderr.startswith(KNOWN_SSH_PQ_WARNING):
        return stderr[len(KNOWN_SSH_PQ_WARNING):], [KNOWN_SSH_PQ_WARNING]
    return stderr, []


def parse_evidence_version(stdout, stderr, returncode=0):
    """Retain the reported client version, commit and original response stream.

    The reviewed Torque qstat version branch writes its two normal lines to
    stderr and exits zero. Accept only that complete shape as the stderr
    exception, so warnings and mixed streams cannot disappear into a version.
    Format labels describe text only, not the actual server dialect, command
    capabilities or permission to cancel. Unknown responses are not defaulted.
    """
    if type(returncode) is not int or returncode != 0 or not all(
            isinstance(value, str) for value in (stdout, stderr)):
        raise ValueError('PBS version query failed or lacks original response text')
    stderr, warnings = split_known_ssh_warning(stderr)
    def result(version, commit, stream, format_name):
        value = dict(version=version, commit=commit, source_stream=stream, format=format_name)
        if warnings:
            value['known_warnings'] = warnings
        return value
    torque = rf'Version: ({_EVIDENCE_VERSION})\nCommit: ([0-9a-f]{{40}})\n'
    if stderr == '':
        match = re.fullmatch(torque, stdout)
        if match:
            return result(match[1], match[2], 'stdout', 'version_commit')
        match = re.fullmatch(rf'pbs_version = ({_EVIDENCE_VERSION})\n', stdout)
        if match:
            return result(match[1], None, 'stdout', 'pbs_version')
    elif stdout == '':
        match = re.fullmatch(torque, stderr)
        if match:
            return result(match[1], match[2], 'stderr', 'version_commit')
    raise ValueError('Unrecognized PBS version response or additional diagnostics')


def parse_evidence_server(text):
    """Read one server and its reported version without swallowing diagnostics.

    A second server, duplicate attribute or indented diagnostic must not become
    an apparently successful identity probe. Wrapped attribute values remain
    data; a word such as warning inside a real attribute is not a diagnostic.
    The returned version is a report, not a supported-dialect or execution tag.
    """
    if not isinstance(text, str):
        raise ValueError('Expected original PBS server response text')
    lines = text.splitlines()
    header = re.fullmatch(r'Server: (\S+)', lines[0]) if lines else None
    if header is None:
        raise ValueError('Expected one PBS server record')
    fields, current = {}, None
    for line in lines[1:]:
        if line == '':
            continue
        attribute = re.fullmatch(r'[ \t]+([A-Za-z][A-Za-z0-9_.-]*) = (.*)', line)
        if attribute:
            current, value = attribute.groups()
            if current in fields:
                raise ValueError('Duplicate PBS server attribute')
            fields[current] = value
            continue
        expanded = line.expandtabs(8)
        if (current is None or current == 'pbs_version' or not expanded.startswith(' ' * 8)
                or re.match(r'(?i)(?:warning|error|fatal|qstat|ssh)\s*:', expanded.lstrip())):
            raise ValueError('Invalid PBS server continuation or diagnostic')
        fields[current] += expanded.lstrip()
    version = fields.get('pbs_version')
    if not isinstance(version, str) or re.fullmatch(_EVIDENCE_VERSION, version) is None:
        raise ValueError('Missing or invalid reported PBS server version')
    return dict(server=header[1], version=version, attributes=fields)


def parse_evidence_job(text, *, job_id, name, username):
    """Bind one qstat record to the original job, server, name and owner.

    Inventory records, arrays and another owner's same-name job cannot stand in
    for the exact submitted job. Keep raw attributes for dialect-specific
    checks; absent runtime/history fields are not converted to zero.
    """
    from ag.status import parse_jobs

    full_job_id(job_id)
    if not isinstance(name, str) or not name:
        raise ValueError('Expected the manifest PBS job name')
    if not isinstance(username, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+', username):
        raise ValueError('Expected the observed PBS username')
    if not isinstance(text, str):
        raise ValueError('Expected original qstat text')
    jobs = parse_jobs(text)
    if len(jobs) != 1 or jobs[0].get('array') or jobs[0]['job_id'] != job_id:
        raise ValueError('PBS evidence requires one exact non-array job and server')
    job = jobs[0]
    owner = job.get('Job_Owner')
    matched_owner = re.fullmatch(r'([A-Za-z0-9_.-]+)(?:@([^\s@]+))?', owner) if isinstance(owner, str) else None
    if job.get('Job_Name') != name or matched_owner is None or matched_owner[1] != username:
        raise ValueError('PBS evidence job name or owner differs')
    state = job.get('job_state')
    if not isinstance(state, str) or not re.fullmatch(r'[A-Z]', state):
        raise ValueError('PBS evidence lacks a valid scheduler state')
    return dict(job_id=job_id, server=job_id.split('.', 1)[1], name=name,
                username=username, owner=owner, state=state,
                attributes={key: value for key, value in job.items() if key != 'job_id'})


def evidence_job_absent(stdout, stderr, returncode, *, job_id):
    """Recognize only Torque's exact unknown-job response for the bound full ID.

    A transport failure or another job's diagnostic must not become a stopped
    observation. The reviewed qstat get_err_msg branches emit either the server
    error text or the 15001 fallback, followed by this job ID and one newline;
    exit(15001) is reported by the shell as 153. Absence alone is not a stop.
    """
    full_job_id(job_id)
    return (type(returncode) is int and returncode == 153 and stdout == ''
            and isinstance(stderr, str) and stderr in (
                f'qstat: Unknown Job Id Error {job_id}\n',
                f'qstat: Error (15001 - Unknown Job Id Error) getting status of job {job_id}\n'))


def evidence_time(value, *, field, tz=None, required=True):
    """Require an unambiguous source time; missing dates cannot prove queue age."""
    if value is None and not required:
        return None
    result, _ = _timestamp(value, tz)
    if result is None:
        raise ValueError(f'Missing or invalid PBS evidence time: {field}')
    return result


def evidence_count(value, *, field, required=True):
    """Do not turn a missing or malformed restart/run count into zero."""
    if value is None and not required:
        return None
    if not isinstance(value, str) or not re.fullmatch(r'0|[1-9][0-9]*', value):
        raise ValueError(f'Missing or invalid PBS evidence count: {field}')
    return int(value)


def evidence_duration(value, *, field, required=True):
    """Keep unknown usage distinct from an explicitly reported zero duration."""
    if value is None and not required:
        return None
    result = duration_seconds(value)
    if result is None:
        raise ValueError(f'Missing or invalid PBS evidence duration: {field}')
    return result


def review_never_started(job, *, observed_at, dialect, origin, tz=None):
    """Review explicit zero launch counts in one known PBS output dialect.

    A job can return to Q after running, and an unset count is omitted from
    qstat. OpenPBS v23.06.06 increments run_count before sending a non-checkpoint
    job to MOM; the reviewed Torque 4.2.10, 6.1.0, 6.1.2 and 6.1.3 sources
    increment start_count before that send. Neither a missing count nor missing
    start/usage fields establishes zero launches. See src/server/req_runjob.c
    (svr_strtjob2): 4.2.10 commit ddf5c4f40091b6157164a8846e5b60f42a5ae7f6,
    lines 1368-1394; 6.1.0 commit 1d115c5454b46ac0b4a6eb800665c7012bce6639,
    lines 1308-1332; 6.1.2 commit 661e092552de43a785c15d39a3634a541d86898e,
    lines 1263-1287. Unset counts are omitted by encode_l in all three sources.

    The caller must authenticate the origin, both raw observations and the
    actual scheduler dialect. This local check does not establish site/version
    support, exclude privileged count changes or authorize cancellation. Queue
    age and the absence of program receipts are checked by the caller.
    """
    counters = {'openpbs-23.06.06': 'run_count', 'torque-4.2.10': 'start_count',
                'torque-6.1.0': 'start_count', 'torque-6.1.2': 'start_count',
                'torque-6.1.3': 'start_count'}
    if not isinstance(dialect, str) or dialect not in counters:
        raise ValueError('PBS never-started evidence requires a reviewed scheduler dialect')
    if type(observed_at) not in (int, float) or not math.isfinite(observed_at) or observed_at < 0:
        raise ValueError('Invalid PBS never-started observation time')
    keys = ('job_id', 'server', 'name', 'username', 'owner')
    if not isinstance(origin, dict) or not isinstance(job, dict):
        raise ValueError('PBS never-started evidence requires original and current job records')
    if any(key not in origin or key not in job or origin[key] != job[key] for key in keys):
        raise ValueError('PBS original and current job identity differ')
    counter = counters[dialect]
    for record in (origin, job):
        attributes = record.get('attributes')
        if (full_job_id(record['job_id']).split('.', 1)[1] != record['server']
                or not isinstance(record['name'], str) or not record['name']
                or not isinstance(record['username'], str)
                or not re.fullmatch(r'[A-Za-z0-9_.-]+', record['username'])
                or not isinstance(record['owner'], str)
                or not re.fullmatch(re.escape(record['username']) + r'(?:@[^\s@]+)?', record['owner'])
                or not isinstance(attributes, dict)
                or any(not isinstance(key, str) or not isinstance(value, str) for key, value in attributes.items())
                or attributes.get('Job_Name') != record['name']
                or attributes.get('Job_Owner') != record['owner']
                or attributes.get('job_state') != record.get('state')):
            raise ValueError('PBS parsed identity differs from its original attributes')
        if record.get('state') not in ('Q', 'H', 'W'):
            raise ValueError('PBS never-started evidence requires queued, held or waiting records')
        if evidence_count(attributes.get(counter), field=counter) != 0:
            raise ValueError('PBS launch count records a previous execution attempt')
        # A second visible launch counter must not contradict the required one.
        for key in ('run_count', 'start_count', 'run_version'):
            if key in attributes and evidence_count(attributes[key], field=key) != 0:
                raise ValueError('PBS launch counters conflict with never-started evidence')
        # Launch/session records conflict with this proof; allocation or
        # checkpoint fields can instead leave it inconclusive. Their presence
        # does not individually prove execution. Resource_List.* and estimated
        # starts remain distinct from these fields.
        started = ('stime', 'start_time', 'start_time_epoch', 'session_id',
                   'exec_host', 'exec_host2', 'exec_vnode', 'exec_host_orig',
                   'exec_vnode_orig', 'exec_host_acct', 'exec_vnode_acct',
                   'restart_name', 'checkpoint_name', 'checkpoint_time',
                   'checkpoint_restart_status', 'comp_time', 'obittime')
        if any(key in attributes for key in started):
            raise ValueError('PBS launch, session, allocation or checkpoint fields prevent never-started proof')
        for key, value in attributes.items():
            if key.startswith(('resources_used.', 'resources_used_acct.', 'resources_used_update.')):
                resource = key.split('.', 1)[1]
                if resource in ('cput', 'walltime'):
                    zero = evidence_duration(value, field=key) == 0
                elif resource in ('cpupercent', 'ncpus'):
                    zero = evidence_count(value, field=key) == 0
                elif resource in ('mem', 'vmem'):
                    # Do not use memory_gb: rounding a small positive usage to
                    # zero would erase contrary execution evidence.
                    zero = bool(re.fullmatch(r'0(?:[kmgtp]?[bw])?', value, flags=re.IGNORECASE))
                else:
                    raise ValueError('Unrecognized PBS usage cannot support never-started evidence')
                if not zero:
                    raise ValueError('PBS record contains nonzero execution usage')
        # qtime/ctime are not required by this launch-count check. When present,
        # reject invalid/future dates instead of silently losing source facts.
        for key in ('qtime', 'ctime'):
            if key in attributes:
                stamp = evidence_time(attributes[key], field=key, tz=tz)
                if datetime.fromisoformat(stamp).timestamp() > observed_at:
                    raise ValueError('PBS job time is after its observation')
    return dict(never_started_observed=True, dialect=dialect, counter_field=counter,
                origin=deepcopy(origin), current=deepcopy(job), observed_at=observed_at,
                cancellation_authorized=False, reroute_authorized=False, live_validated=False)
