"""ag command line, with optional T2/T5 subcommand registration."""
import argparse
from contextlib import ExitStack, contextmanager
from importlib import import_module
import json
import os
from pathlib import Path
import sys
from ag import __version__
from ag.config import load_config, select_cluster, for_manifest, RESOURCE_TIERS


CONFIG_COMMANDS = ('pbs-retirement', 'init', 'prepare', 'approve', 'approve-cancel', 'submit', 'status', 'fetch', 'snapshot',
                   'cancel', 'list', 'doctor', 'monitor', 'review', 'clusters', 'nodes', 'overview', 'backlog', 'timings')


def autonomous_args(args):
    fields = {'run_id': 'run', 'token': 'token', 'plan_sha256': 'plan_sha256',
              'policy_name': 'autonomous_policy', 'object_id': 'object_id', 'job_class': 'job_class'}
    values = {key: getattr(args, option, None) for key, option in fields.items()}
    failure = getattr(args, 'failure_class', None)
    if not any(value is not None for value in values.values()) and failure is None:
        return None
    if any(value is None for value in values.values()):
        raise ValueError('Autonomous actions require policy, run, token, plan SHA, object and class together')
    return dict(values, failure_class=failure)


def _invocation_pbs_policy(args, cfg):
    from ag import attempt, node_targeting
    if autonomous_args(args) is not None:
        raise ValueError('Manual PBS node policy is unavailable to autonomous actions')
    if args.command == 'submit':
        if len(args.ids) != 1:
            raise ValueError('Manual PBS node policy requires exactly one prepared Attempt')
        manifest = attempt.read_manifest(attempt.find(cfg, args.ids[0]))
        cluster = manifest.get('cluster', 'default')
        target = manifest.get('node_target', {}).get('name')
    else:
        cluster = args.cluster
        target = getattr(args, 'target_node', None)
    policy = json.loads(args.pbs_node_policy.read_bytes())
    effective = node_targeting.with_manual_account_policy(cfg, cluster, policy)
    if args.command == 'nodes':
        if not args.live:
            raise ValueError('Manual PBS node policy discovery requires --live')
    elif target not in policy['manual_account_nodes']:
        raise ValueError('Target is outside the explicit manual PBS node policy')
    return effective


@contextmanager
def observation_context(args, path, *, action):
    """Validate an observation lease without holding state locks over IO.

    Plan expiry is allowed by T184's read-action checks. The current confirmed
    plan, runtime versions and wake ownership still have to match. Ordinary
    status/snapshot/fetch publish local files and use the backend manual writer.
    """
    from ag import autonomy
    values = [getattr(args, key, None) for key in ('run', 'token', 'plan_sha256')]
    if any(value is not None for value in values):
        if not all(values):
            raise ValueError('Observation requires run, token and plan SHA together')
        from ag.locks import study_operation
        with study_operation(args.config, path.parent.parent.name):
            def check():
                with autonomy.action_guard(args.config, path.parent.parent.name, values[0], values[1],
                                           action=action, plan_sha256=values[2]) as snapshot:
                    return snapshot['seq'], snapshot['journal_sha256']

            source = check()

            def publication():
                return autonomy.observation_publication_guard(args.config, path.parent.parent.name,
                    values[0], values[1], action=action, plan_sha256=values[2], expected_source=source)
            yield {'check': check, 'publication': publication}
    else:
        manual_action = 'fetch' if action == 'fetch' else args.command
        with autonomy.manual_write_guard(args.config, path.parent.parent.name,
                                          action=manual_action, attempt_ids=[path.name]):
            # The operation lock excludes initialize/begin while IO is in
            # flight. A study with no autonomy therefore retains its ordinary
            # observation API; an existing autonomy store shares cancel's fence.
            if (path.parent.parent / 'autonomy').exists():
                @contextmanager
                def publication():
                    with autonomy.manual_publication_guard(args.config, path.parent.parent.name) as current:
                        # Automatic facts distinguishes explicit ownership from
                        # this manual writer. Retain the same fence.
                        # Status still needs the state for bound observations.
                        yield None if action == 'fetch' else current
                yield {'publication': publication}
            else:
                yield None


class ObservationTransport:
    """Recheck the read lease between fixed read operations and transfers."""
    def __init__(self, transport, check):
        self.transport, self.check = transport, check

    def __getattr__(self, name):
        return getattr(self.transport, name)

    def run(self, command):
        self.check()
        result = self.transport.run(command)
        self.check()
        return result

    def download(self, manifest, name, local):
        self.check()
        result = self.transport.download(manifest, name, local)
        self.check()
        return result

    def upload(self, *args, **kwargs):
        raise ValueError('Observation cannot upload remote files')


def _approve(cfg, args, approval):
    scoped = (args.cluster, args.template, args.max_cores_per_job, args.max_walltime, args.max_attempts)
    if not args.range:
        if any(option is not None for option in scoped) or args.allowed_node or args.allow_relaxed:
            raise ValueError('Scope options require --range')
        return approval.create(cfg, args.study, args.attempt, args.quote, args.hours)
    nodes = {}
    for item in args.allowed_node:
        cluster, separator, node = item.partition(':')
        if not separator or not cluster or not node:
            raise ValueError('--allowed-node requires CLUSTER:NODE')
        nodes.setdefault(cluster, []).append(node)
    return approval.create_range(cfg, args.study, args.quote, clusters=args.cluster, templates=args.template,
                                 max_cores_per_job=args.max_cores_per_job, max_walltime=args.max_walltime,
                                 max_attempts=args.max_attempts, allowed_nodes=nodes or None,
                                 allow_relaxed=args.allow_relaxed, hours=args.hours)


def _observation_options(transport, observation):
    if observation is None:
        return transport, {}
    if 'check' in observation:
        transport = ObservationTransport(transport, observation['check'])
    return transport, {'publication': observation['publication']}


def _item_error(id_, exc):
    return dict(attempt_id=id_, error=str(exc), cli_exit_code=(
        1 if isinstance(exc, (ValueError, FileExistsError)) else 2))


def _status_command(cfg, args, make_transport):
    from ag import attempt, cancel, status
    from ag.config import scheduler_kind

    ids = getattr(args, 'ids', None)
    id_ = getattr(args, 'id', None)
    ids = ids or ([id_] if id_ else [])
    if ids and args.study:
        raise ValueError('Use an Attempt ID or --study, not both')
    ids = ids or [row['attempt_id'] for row in attempt.all_attempts(cfg, args.study)]
    results = [None] * len(ids)

    from ag.transport import STATUS_BUDGET_SECONDS, status_budget
    from time import monotonic

    def observe(index, path, selected, observation, prefetched=None, batch_seconds=0):
        transport = make_transport(selected, read_only=True)
        transport, options = _observation_options(transport, observation)
        transport = status.StatusQueueTransport(transport)
        if prefetched is not None:
            options['prefetched'] = prefetched
        with status_budget(STATUS_BUDGET_SECONDS - batch_seconds):
            result = cancel.observe_status(selected, path, transport, **options)
        results[index] = dict(attempt_id=ids[index], **result)

    def collect_error(index, exc):
        if len(ids) == 1:
            raise exc
        results[index] = _item_error(ids[index], exc)

    # A claimed Attempt must enter the T251 lock before its exact queue query.
    # Lease-bound observations retain their existing per-operation checks.
    share = len(ids) > 1 and not any(getattr(args, key, None) for key in ('run', 'token', 'plan_sha256'))
    groups = {}
    for index, id_ in enumerate(ids):
        try:
            path = attempt.find(cfg, id_)
            selected = for_manifest(cfg, attempt.read_manifest(path))
            if (share and not os.path.lexists(path / '.cancel-claim')
                    and not os.path.lexists(path.parent.parent / 'autonomy')):
                kind = scheduler_kind(selected)
                manifest, current, job = attempt.local_record(path, selected['_cluster'], kind)
                if (job is not None and status.can_share(current, kind)
                        and current.get('node_placement', {}).get('state') != 'mismatch'):
                    groups.setdefault(selected['_cluster'], []).append((index, path, selected, manifest, current, job))
                    continue
            with observation_context(args, path, action='observe') as observation:
                observe(index, path, selected, observation)
        except (ValueError, OSError, KeyError) as exc:
            collect_error(index, exc)

    for group in groups.values():
        with ExitStack() as stack:
            # Match batch submit's canonical path order. Only one flock and
            # history check per study, regardless of the order of Attempt IDs.
            from ag import autonomy
            batches = {}
            for item in group:
                batches.setdefault(item[1].parent.parent, []).append(item)
            ready = []
            for root, items in sorted(batches.items(), key=lambda pair: str(pair[0])):
                try:
                    targets = sorted({item[1].name for item in items})
                    stack.enter_context(autonomy.manual_write_guard(cfg, root.name, action='status',
                                                                     attempt_ids=targets))
                except (ValueError, OSError, KeyError) as exc:
                    for index, *_ in items:
                        collect_error(index, exc)
                    continue
                for index, path, selected, manifest, current, job in items:
                    # Cancellation or initialization may have won the lock
                    # after the optimistic grouping read. Never share that query.
                    if os.path.lexists(path / '.cancel-claim') or os.path.lexists(root / 'autonomy'):
                        try:
                            with observation_context(args, path, action='observe') as observation:
                                observe(index, path, selected, observation)
                        except (ValueError, OSError, KeyError) as exc:
                            collect_error(index, exc)
                    else:
                        ready.append((index, path, selected, manifest, current, job, None))
            queues = {}
            batch_seconds = 0
            if len(ready) > 1 and len({item[5] for item in ready}) == len(ready):
                transport = make_transport(ready[0][2], read_only=True)
                if hasattr(transport, 'record_to'):
                    transport.record_to([])
                started = monotonic()
                try:
                    with status_budget():
                        queues = status.probe_status(ready[0][2], [(item[3], item[5]) for item in ready], transport)
                except ValueError:
                    # Discard a damaged envelope. An exact new read may isolate
                    # malformed bytes specific to a different job.
                    pass
                except (OSError, KeyError) as exc:
                    for index, *_ in ready:
                        collect_error(index, exc)
                    continue
                finally:
                    batch_seconds = monotonic() - started
            for index, path, selected, manifest, current, job, observation in ready:
                prefetched = (manifest, current, queues[job]) if job in queues else None
                try:
                    observe(index, path, selected, observation, prefetched=prefetched, batch_seconds=batch_seconds)
                except (ValueError, OSError, KeyError) as exc:
                    collect_error(index, exc)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        print(status.format_status(results))
    return max((row.get('cli_exit_code', 3 if row.get('state') == 'unknown' else 0) for row in results), default=0)


def _fetch_command(cfg, args, make_transport, real_transport_type):
    from ag import attempt, fetch

    results = []
    ids = getattr(args, 'ids', None) or [args.id]
    incomplete = getattr(args, 'incomplete', False)
    no_facts = getattr(args, 'no_facts', False)
    for id_ in ids:
        try:
            path = attempt.find(cfg, id_)
            manifest = attempt.read_manifest(path)
            selected = for_manifest(cfg, manifest)
            transport = make_transport(selected, read_only=True)
            with observation_context(args, path, action='fetch') as observation:
                # Preserve first-failure stop even when the observation
                # wrapper hides the concrete SSH transport.
                if incomplete and isinstance(transport, real_transport_type):
                    transport = fetch._IncompleteSSHTransport(selected)
                transport, options = _observation_options(transport, observation)
                result = fetch.fetch(selected, path, transport, add_missing=args.add_missing,
                                     incomplete=incomplete, **options)
                skip = ('add-missing' if args.add_missing else
                        'no-facts' if no_facts else
                        'checkpoint-conversion' if manifest['template'] == 'formchk' else None)
                result['facts'] = fetch.auto_facts(path, skip=skip, **options)
            results.append(result)
        except (ValueError, OSError, KeyError) as exc:
            if len(ids) == 1:
                raise
            results.append(_item_error(id_, exc))
    print(json.dumps(results[0] if len(ids) == 1 else results, ensure_ascii=False, indent=2))
    return max((row.get('cli_exit_code', 0) for row in results), default=0)


def core_command(args):
    from ag import approval, attempt, cancel, doctor, snapshot, study, submit
    from ag.transport import SSHTransport, _SSH_TRANSPORT_TYPE
    cfg = args.config
    command = args.command
    if command == 'status':
        return _status_command(cfg, args, SSHTransport)
    if command == 'fetch':
        return _fetch_command(cfg, args, SSHTransport, _SSH_TRANSPORT_TYPE)
    if command in ('backlog', 'timings'):
        from ag.backlog import run
        return run(cfg, args)
    if command == 'monitor':
        from ag.monitor import run, retry
        if args.retry is not None:
            return retry(cfg, args.retry, auth_fixed=args.auth_fixed, json_output=args.json, track=args.track)
        if args.auth_fixed:
            raise ValueError('--auth-fixed requires --retry')
        return run(cfg, args.watch, json_output=args.json)
    if command == 'review':
        from ag import review
        result = review.run(cfg, args.action, args.id, card=getattr(args, 'card', None),
                            run_id=getattr(args, 'run', None), token=getattr(args, 'token', None),
                            plan_sha256=getattr(args, 'plan_sha256', None))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(args.action == 'check' and (not result['complete'] or result['stale']))
    if command == 'clusters':
        from ag.clusters import describe
        result = describe(cfg, verify_studies_root=args.verify_studies_root)
    elif command == 'overview':
        from ag.overview import summarize
        result = summarize(cfg, args.study)
    elif command == 'nodes':
        from ag.node_targeting import candidates
        result = candidates(cfg, args.cluster, live=args.live)
    elif command == 'pbs-retirement':
        from ag import pbs_retirement
        assertions = json.loads(Path(args.assertions).read_bytes()) if args.assertions else dict(manual=[], departed=[])
        result = pbs_retirement.review(cfg, args.group, assertions, seal=args.seal_sha256, quote=args.quote)
    elif command == 'init':
        result = study.init(cfg, args.directory)
    elif command == 'approve':
        result = _approve(cfg, args, approval)
    elif command == 'approve-cancel':
        if len(args.attempt) != 1:
            raise ValueError('approve-cancel requires exactly one --attempt')
        result = approval.create_cancel(cfg, args.study, args.attempt[0], args.quote, args.hours)
    elif command == 'prepare':
        if len(args.parent) != len(args.relation):
            raise ValueError('Each --parent needs one --relation, in matching order')
        params = {}
        for item in args.param:
            key, _, value = item.partition('=')
            if key in params:
                raise ValueError('Duplicate template parameter')
            params[key] = value
        result = attempt.prepare(cfg, study_name=args.study, template=args.template,
                                 autonomous=autonomous_args(args),
                                 input_path=args.input, tier=args.tier, cores=args.cores, mem_gb=args.mem_gb,
                                 walltime=args.walltime,
                                 label=args.label, params=params, method_basis=args.method_basis,
                                 constraints=args.constraints, cluster=args.cluster, card=args.card,
                                 target_node=args.target_node, node_fraction=args.node_fraction,
                                 allow_queue=args.allow_queue, replacement_of=args.replacement_of,
                                 relaxed_input=args.relaxed_input, include_files=args.include_file,
                                 parent_chk=args.parent_chk, analysis=args.analysis, grid=args.grid, fragments=args.fragments,
                                 parents=[dict(attempt_id=p, relation=r) for p, r in zip(args.parent, args.relation)])
        if not args.json:
            print(attempt.summary(cfg, result))
            return 0
    elif command == 'list':
        if getattr(args, 'with_monitor', False):
            from ag.monitor_view import progress
            result = progress(cfg, args.study)
        else:
            result = attempt.all_attempts(cfg, args.study)
    else:
        # Select from immutable Attempt identity before constructing SSH options.
        if command == 'doctor':
            cfg = select_cluster(cfg, getattr(args, 'cluster', 'default'))
        elif command == 'snapshot':
            path = snapshot.find(cfg, args.id, args.study)
            cfg = for_manifest(cfg, attempt.read_manifest(path))
        elif command == 'cancel':
            cfg = for_manifest(cfg, attempt.read_manifest(attempt.find(cfg, args.id)))
        elif command == 'submit':
            cfg = submit.preflight(cfg, args.ids)
        transport = SSHTransport(cfg, read_only=command in ('doctor', 'snapshot'))
        if command == 'doctor':
            result = doctor.doctor(cfg, transport)
            result['approval_policies'] = cfg.get('approval', {}).get('policies', {})
        elif command == 'submit':
            result = submit.submit(cfg, args.ids, transport, approval_id=args.approval,
                                   policy_name=args.policy, autonomous=autonomous_args(args),
                                   wait_reason=getattr(args, 'wait_reason', None), json_output=args.json)
        elif command == 'snapshot':
            with observation_context(args, path, action='observe') as observation:
                options = {}
                if observation is not None:
                    if 'check' in observation:
                        transport = ObservationTransport(transport, observation['check'])
                    options['publication'] = observation['publication']
                result = snapshot.capture(cfg, path, transport, max_bytes=args.max_bytes, **options)
        else:
            result = cancel.cancel(cfg, attempt.find(cfg, args.id), transport,
                                   approval_id=args.approval, policy_name=args.policy)
    if command == 'snapshot' and not args.json:
        print(snapshot.format_snapshot(result))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    if command == 'doctor' and result.get('ok') is False:
        return 2
    return 0


def register(subparsers):
    for name in CONFIG_COMMANDS:
        p = subparsers.add_parser(name)
        p.add_argument('--json', action='store_true')
        p.set_defaults(func=core_command)
        if name in ('prepare', 'submit'):
            p.add_argument('--autonomous-policy', help='Plan-bound rule; never falls back to manual approval')
            p.add_argument('--run', help='Current autonomous wake identity')
            p.add_argument('--token', help='Current wake lease token')
            p.add_argument('--plan-sha256', help='Confirmed immutable plan hash')
            p.add_argument('--object-id', help='Object within the confirmed plan scope')
            p.add_argument('--job-class', choices=('main', 'small'))
            p.add_argument('--failure-class', help='Confirmed failure class for a bounded remedy')
        if name in ('status', 'snapshot', 'fetch'):
            p.add_argument('--run', help='Current autonomous observation wake')
            p.add_argument('--token', help='Current observation lease token')
            p.add_argument('--plan-sha256', help='Confirmed plan hash; plan expiry alone does not block observation')
        if name in ('prepare', 'doctor', 'nodes'):
            p.add_argument('--cluster', default='default')
        if name == 'nodes':
            p.add_argument('--live', action='store_true', help='Query configured manual PBS account nodes directly')
        if name in ('nodes', 'prepare', 'submit'):
            p.add_argument('--pbs-node-policy', type=Path, metavar='FILE',
                           help='Use a private manual PBS node policy for this invocation')
        if name == 'pbs-retirement':
            p.add_argument('--group', required=True, help='Exact manual writer registration group')
            p.add_argument('--assertions', help='Local JSON with reviewed external bindings and departed IDs')
            p.add_argument('--seal-sha256', help='SHA-256 from the reviewed proposal')
            p.add_argument('--quote', help='Verbatim owner approval of this retirement')
        if name == 'init':
            p.add_argument('directory')
        elif name == 'clusters':
            p.add_argument('--verify-studies-root', metavar='PATH',
                           help='Compare resolved study roots; return only a boolean, never paths')
        elif name == 'review':
            actions = p.add_subparsers(dest='action', required=True)
            for action in ('init', 'check'):
                child = actions.add_parser(action)
                child.add_argument('id')
                if action == 'init':
                    child.add_argument('--card', help='Recipe for legacy manifests without a recorded card')
                    child.add_argument('--run', help='Current autonomous review wake')
                    child.add_argument('--token', help='Current owner lease token')
                    child.add_argument('--plan-sha256', help='Confirmed plan hash')
                child.add_argument('--json', action='store_true', default=argparse.SUPPRESS)
            from ag._review_manifest import run as review_manifest
            child = actions.add_parser('manifest', help='Freeze a signature evidence inventory')
            child.add_argument('directory', nargs='?', help='Local study directory')
            child.add_argument('--study', help='Local study directory (alternative to positional)')
            child.add_argument('--accept-unresolved', action='store_true',
                               help='Confirm the listed unresolved references before writing')
            child.add_argument('--run', help='Current autonomous review wake')
            child.add_argument('--token', help='Current owner lease token')
            child.add_argument('--plan-sha256', help='Confirmed plan hash')
            child.add_argument('--json', action='store_true', default=argparse.SUPPRESS)
            child.set_defaults(func=review_manifest)
        elif name == 'monitor':
            from ag.monitor import watch_seconds
            mode = p.add_mutually_exclusive_group()
            mode.add_argument('--watch', type=watch_seconds, metavar='SECONDS',
                              help='Sample in the foreground every 30–600 seconds; Ctrl-C exits')
            mode.add_argument('--retry', metavar='ENTRY', help='Queue one local monitor retry')
            p.add_argument('--track', action='store_true',
                           help='Return a retry identity (requires --retry and --json)')
            p.add_argument('--auth-fixed', action='store_true',
                           help='Confirm authentication or host-key configuration has been repaired')
        elif name == 'prepare':
            p.add_argument('--study', required=True)
            p.add_argument('--template', choices=('gaussian', 'gaussian-cp', 'xtb', 'crest', 'multiwfn', 'formchk'), required=True)
            p.add_argument('--input', help='Program input; omit for Multiwfn IGMH or FormChk')
            p.add_argument('--relaxed-input', action='store_true',
                           help='Gaussian only: accept controlled advanced syntax; method remains unverified')
            p.add_argument('--include-file', action='append', default=[], metavar='PATH',
                           help='Explicit regular @include attachment for --relaxed-input; repeatable')
            p.add_argument('--analysis', choices=('igm', 'igmh'))
            p.add_argument('--grid', choices=('low', 'medium', 'high'))
            p.add_argument('--fragments', help='Multiwfn: fragment,atoms (2–4); gaussian-cp: fragment,atoms,charge,multiplicity (exactly 2)')
            p.add_argument('--card', help='Recipe name; capture its text, Skills Git commit and dirty state')
            p.add_argument('--constraints', help='xTB/CREST xcontrol file, bundled as constraints.inp')
            p.add_argument('--target-node', help='Exact PBS or Slurm node; no automatic selection')
            p.add_argument('--node-fraction', choices=('1/2', '1/4', '1'), help='PBS CPU fraction')
            p.add_argument('--allow-queue', action='store_true',
                           help='Permit a named PBS request to queue when current node resources are occupied')
            p.add_argument('--tier', choices=RESOURCE_TIERS,
                           help='Base tier; omit if both resources are given or the entry has a default tier')
            p.add_argument('--cores', type=int, help='Override the scheduler CPU request')
            p.add_argument('--mem-gb', type=int, help='Override the scheduler memory request in GiB')
            p.add_argument('--replacement-of', metavar='ATTEMPT_ID', help='Link to an existing Attempt in this study')
            p.add_argument('--walltime', required=True)
            p.add_argument('--label', required=True)
            p.add_argument('--method-basis', required=True,
                           metavar='文献先例/本课题既有方案/兜底方法',
                           help='文献先例：DOI 及位置；本课题既有方案：来源，且声明不是文献先例、精度未经验证；兜底方法：明确声明')
            p.add_argument('--parent', action='append', default=[])
            p.add_argument('--parent-chk', help='Parent Attempt ID:checkpoint filename; '
                           'FormChk also accepts a verified cancelled parent')
            p.add_argument('--relation', action='append', default=[])
            p.add_argument('--param', action='append', default=[], help='Template option, e.g. --param=--gfn=2 or --param=--quick')
        elif name == 'overview':
            p.add_argument('--study', help='Limit the local study and lock summary to one study')
        elif name in ('approve', 'approve-cancel'):
            p.add_argument('--study', required=True)
            p.add_argument('--quote', required=True, help='Verbatim explicit approval from the human in this study conversation')
            p.add_argument('--hours', type=float, default=24, help='Validity in hours, positive and at most 24')
            if name == 'approve':
                kind = p.add_mutually_exclusive_group(required=True)
                kind.add_argument('--attempt', action='append')
                kind.add_argument('--range', action='store_true', help='Approve a scope for future manual submissions')
                p.add_argument('--cluster', action='append', help='Allowed configured cluster, repeatable')
                p.add_argument('--template', action='append', help='Allowed program template, repeatable')
                p.add_argument('--max-cores-per-job', type=int)
                p.add_argument('--max-walltime')
                p.add_argument('--max-attempts', type=int)
                p.add_argument('--allowed-node', action='append', default=[], metavar='CLUSTER:NODE')
                p.add_argument('--allow-relaxed', action='store_true')
            else:
                p.add_argument('--attempt', action='append', required=True, help='Single Attempt ID')
        elif name == 'submit':
            p.add_argument('ids', nargs='+')
            p.add_argument('--wait-reason', help='Record the known reason for delay before dispatch')
            authorization = p.add_mutually_exclusive_group()
            authorization.add_argument('--approval', help='One-time or range approval ID in the same study')
            authorization.add_argument('--policy', help='Explicit machine-local approval policy name')
        elif name == 'snapshot':
            from ag.snapshot import DEFAULT_MAX_BYTES
            p.add_argument('id')
            p.add_argument('--study')
            p.add_argument('--max-bytes', type=int, default=DEFAULT_MAX_BYTES,
                           help='Copy at most this many trailing log bytes (default: 20000000)')
        elif name == 'cancel':
            p.add_argument('id')
            authorization = p.add_mutually_exclusive_group()
            authorization.add_argument('--approval', help='Single-use cancel approval for this Attempt')
            authorization.add_argument('--policy', help='Explicit machine-local cancel policy name')
        elif name == 'fetch':
            p.add_argument('ids', nargs='+', metavar='ID')
            p.add_argument('--no-facts', action='store_true',
                           help='Skip automatic local facts parsing after successful fetch')
            mode = p.add_mutually_exclusive_group()
            mode.add_argument('--add-missing', action='store_true',
                              help='Verify existing outputs and collect only missing files for a fetched Attempt')
            mode.add_argument('--incomplete', action='store_true',
                              help='Read-only fetch of available outputs after verified job termination')
        elif name in ('status', 'list', 'backlog', 'timings'):
            p.add_argument('--study')
            if name == 'status':
                p.add_argument('ids', nargs='*', metavar='ID')
            if name == 'list':
                p.add_argument('--with-monitor', action='store_true',
                               help='Show cached progress for --study and IDs needing formal status (no remote query)')
            if name == 'backlog':
                p.add_argument('--archived', action='append', default=[], metavar='ID',
                               help='Explicitly list a historical Attempt outside the active backlog; repeatable')
                p.add_argument('--needs-successor', action='append', default=[], metavar='ID',
                               help='Explicitly identify an Attempt that still needs a successor; repeatable')


def main(argv=None):
    command = list(sys.argv[1:] if argv is None else argv)
    if command[:2] == ['autonomy', 'audit-reservations']:
        # Use python -B at process startup too: package/CLI import precedes main.
        previous = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            parser = argparse.ArgumentParser(prog='ag')
            from ag.autonomy import register as register_autonomy
            register_autonomy(parser.add_subparsers(dest='command', required=True))
            args = parser.parse_args(command)
            return args.func(args)
        finally:
            sys.dont_write_bytecode = previous
    parser = argparse.ArgumentParser(prog='ag')
    parser.add_argument('--version', action='version', version=__version__)
    subparsers = parser.add_subparsers(dest='command')
    register(subparsers)
    from ag.autonomy import register as register_autonomy
    register_autonomy(subparsers)
    from ag.route import register as register_route
    register_route(subparsers)
    from ag.parent_chk_report import register as register_parent_chk_report
    register_parent_chk_report(subparsers)
    from ag.capacity import register as register_capacity
    register_capacity(subparsers)
    from ag.xtb_hessian import register as register_xtb_hessian
    register_xtb_hessian(subparsers)
    for name in ('facts', 'thermo', 'dedup', 'cluster', 'graph', 'irc_compare', 'profile', 'coverage', 'scan_peak', 'qst_endpoints', 'topology', 'mode_review', 'fragments', 'ensemble', 'channel_coverage', 'asm', 'irc_review', 'nci_report', 'cp_report', 'catalog', 'g0'):
        module_name = f'ag.{name}'
        try:
            module = import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name != module_name:
                raise
            continue
        module.register(subparsers)
    args = parser.parse_args(argv)
    if not hasattr(args, 'func'):
        parser.print_help()
        return 0
    from ag.submit import UnknownSubmission
    try:
        if args.command == 'list' and args.with_monitor and not args.study:
            raise ValueError('--with-monitor requires --study')
        if args.command == 'monitor' and args.track and (args.retry is None or not args.json):
            raise ValueError('--track requires --retry and --json')
        if args.command == 'autonomy' or (args.command in CONFIG_COMMANDS and not (args.command == 'review' and args.action == 'manifest')):
            args.config = load_config(local_only=True) if args.command in (
                'review', 'approve', 'approve-cancel', 'autonomy', 'overview', 'backlog', 'timings') else load_config()
            if getattr(args, 'pbs_node_policy', None) is not None:
                args.config = _invocation_pbs_policy(args, args.config)
        return args.func(args)
    except UnknownSubmission as exc:
        code = 3
        error = exc
    except (ValueError, FileExistsError) as exc:
        code = 1
        error = exc
    except (OSError, KeyError) as exc:
        code = 2
        error = exc
    diagnostic = None
    if args.command == 'submit':
        from ag.budget import Diagnostic
        from ag.submit import failure_message
        message = failure_message(error)
        detail = getattr(error, 'diagnostic', None)
        if type(detail) is Diagnostic:
            diagnostic = detail.public()
    else:
        message = str(error)
    if args.command == 'clusters':
        # This discovery endpoint must not leak paths or config values through
        # exception text, even when loading the configuration itself fails.
        message = 'Cannot read local cluster configuration or budget; check local files'
    cancellation = getattr(error, 'cancellation', None)
    if getattr(args, 'json', False):
        result = {'error': message, 'exit_code': code}
        if diagnostic is not None:
            result['diagnostic'] = diagnostic
        if cancellation is not None:
            result['cancellation'] = cancellation
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(message, file=sys.stderr)
        if cancellation is not None:
            print(json.dumps({'cancellation': cancellation}, ensure_ascii=False), file=sys.stderr)
    return code


if __name__ == '__main__':
    raise SystemExit(main())
