"""Read-only backlog stages and measured wall-clock history."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from statistics import median

from ag import attempt, fetch, review, slurm, study
from ag.pbs import duration_seconds


def _records(cfg, name):
    root = Path(cfg['local']['studies_root'])
    paths = (study.locate(cfg, name) / 'attempts').glob('*') if name else root.glob('*/attempts/*')
    for path in sorted(paths, key=attempt._path_order):
        if not path.is_dir() and not path.is_symlink():
            continue
        try:
            yield path, attempt.local_record(study.local_path(root, path))
        except (OSError, ValueError, KeyError):
            yield path, None


def _stamp(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _events(root):
    """Only stable lifecycle event times count toward backlog age."""
    path = study.local_path(root, root / 'journal.jsonl')
    events = {}
    if not path.is_file():
        return events
    with path.open(encoding='utf-8') as handle:
        for line in handle:
            row = json.loads(line)
            key = (row.get('attempt_id'), row.get('result'))
            if row.get('action') == 'state' and key[1] in ('finished', 'fetched'):
                timestamp = _stamp(row.get('ts'))
                if timestamp is not None and key not in events:
                    events[key] = timestamp
    return events


def _review_time(path):
    # A review skeleton or review based on missing/stale facts is not a
    # completed review. File mtime dates the local reviewed document.
    target = study.local_path(path.parent.parent, path / 'review.md')
    facts = study.local_path(path.parent.parent, path / 'facts.json')
    if not target.is_file() or not facts.is_file():
        return None
    before = target.stat()
    result = review.check(path)
    after = target.stat()
    if (result['complete'] and not result['stale']
            and (before.st_ino, before.st_mtime_ns, before.st_size) == (after.st_ino, after.st_mtime_ns, after.st_size)):
        return datetime.fromtimestamp(after.st_mtime, timezone.utc)
    return None


def _stage(row, phase, source, stamp, now):
    if stamp is not None and stamp > now:
        stamp = None
    return dict(row, stage=phase, since=stamp.isoformat() if stamp is not None else None,
                since_source=source if stamp is not None else None,
                age_hours=(now - stamp).total_seconds() / 3600 if stamp is not None else None)


def backlog(cfg, name=None, *, archived=(), needs_successor=()):
    groups = defaultdict(list)
    occurrences = Counter()
    for path, record in _records(cfg, name):
        groups[path.parent.parent].append((path, record))
        occurrences[path.name] += 1
    for id_ in set(archived) | set(needs_successor):
        study.identifier(id_)
        if occurrences[id_] != 1:
            raise ValueError(f'Attempt {id_}: explicit backlog ID missing or ambiguous')
    if set(archived) & set(needs_successor):
        raise ValueError('An archived Attempt cannot be marked as needing a successor')
    now = datetime.now(timezone.utc)
    reports = []
    for root, records in groups.items():
        report = dict(study_id=root.name, finished_unfetched=[], fetched_unreviewed=[],
                      reviewed_waiting_for_successor=[], reviewed_without_successor=[],
                      archived=[], unknown=[])
        try:
            events = _events(root)
        except (OSError, ValueError, AttributeError, TypeError):
            events = {}
        parents = set()
        parent_evidence_complete = True
        for _, record in records:
            if record is None:
                parent_evidence_complete = False
                continue
            try:
                parents.update(study.identifier(parent['attempt_id']) for parent in record[0].get('parents', []))
            except (KeyError, TypeError, ValueError):
                parent_evidence_complete = False
        for path, record in records:
            current = record[1] if record is not None else {}
            row = dict(attempt_id=path.name, state=current.get('state'))
            if path.name in archived:
                report['archived'].append(row)
                continue
            if record is None:
                report['unknown'].append(dict(row, reason='invalid_local_record'))
                continue
            manifest, current, job = record
            lifecycle = current['state']
            try:
                incomplete = fetch.incomplete_record(path) if lifecycle in (
                    'finished', 'fetched', 'interrupted', 'cancelled') else None
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                report['unknown'].append(dict(row, reason='invalid_incomplete_receipt'))
                continue
            if lifecycle == 'finished' and incomplete is None:
                receipts = current.get('receipts')
                verified_receipts = attempt.receipt_elapsed(current, manifest, job) != '未知'
                if verified_receipts:
                    stamp = _stamp(receipts['exit'].get('finished_at'))
                else:
                    stamp = None
                phase = 'finished_unfetched'
                event = events.get((path.name, 'finished'))
                report[phase].append(_stage(row, phase, 'exit_receipt' if stamp else 'journal.finished',
                                            stamp or event, now))
            elif lifecycle == 'fetched' or incomplete is not None:
                if incomplete is not None:
                    fetched_at, fetched_source = _stamp(incomplete[1].get('created_at')), 'incomplete_fetch_receipt'
                else:
                    fetched_at, fetched_source = events.get((path.name, 'fetched')), 'journal.fetched'
                try:
                    reviewed_at = _review_time(path)
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    report['unknown'].append(dict(row, reason='invalid_review_evidence'))
                    continue
                if reviewed_at is None:
                    phase = 'fetched_unreviewed'
                    report[phase].append(_stage(row, phase, fetched_source, fetched_at, now))
                elif path.name not in parents:
                    if not parent_evidence_complete:
                        report['unknown'].append(dict(row, reason='successor_presence_unknown'))
                        continue
                    explicit = path.name in needs_successor
                    phase = 'reviewed_waiting_for_successor' if explicit else 'reviewed_without_successor'
                    report[phase].append(_stage(dict(row, successor_required=True if explicit else None),
                                                phase, 'review_mtime', reviewed_at, now))
            elif lifecycle in ('interrupted', 'cancelled', 'unknown', 'awaiting_second_observation'):
                report['unknown'].append(dict(row, reason='verified_end_or_fetch_unavailable'))
        reports.append(report)
    return dict(studies=reports)


def _timing_fields(path, manifest):
    from ag._parse_outputs import _route_has
    from ag._profile_sources import protocol

    try:
        facts, _ = review.facts_snapshot(path)
        if facts.get('schema') != 'ag-facts/1' or facts.get('program') != manifest['template']:
            facts = {}
    except (OSError, ValueError):
        facts = {}
    science = manifest.get('science')
    if not isinstance(science, dict):
        science = {}
    template = manifest.get('template')
    route = facts.get('route') if isinstance(facts.get('route'), str) else science.get('route')
    task_type = template if isinstance(template, str) else 'unknown'
    basis_scale = None
    if template in ('gaussian', 'gaussian-cp'):
        task = 'unknown'
        if isinstance(route, str) and route.strip():
            kinds = [name for name in ('opt', 'freq', 'irc', 'scan', 'stable') if _route_has(route, name)]
            if 'scan' not in kinds and science.get('scan'):
                kinds.append('scan')
            task = '+'.join(kinds) or ('sp' if _route_has(route, 'sp') or '/' in route else 'unknown')
        task_type += ':' + task
        # Prefer the number of basis functions when explicitly recorded. A
        # known basis label is a coarser grouping; atom count stays auxiliary.
        count = facts.get('basis_functions')
        if type(count) is int and count > 0:
            basis_scale = f'{count} functions'
        else:
            try:
                layers = [section.get('route') for section in (facts.get('job_sections') or [])]
                basis_labels = set()
                for layer in layers or [route]:
                    method = protocol(layer, facts.get('multiplicity') or science.get('multiplicity'))
                    basis_labels.add((method['basis'], method['basis_function_type']))
                if len(basis_labels) == 1:
                    basis, kind = basis_labels.pop()
                    basis_scale = f'{basis} ({kind})'
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
    atoms = facts.get('n_atoms', science.get('n_atoms'))
    return task_type, basis_scale, atoms if type(atoms) is int and atoms > 0 else None


def _duration(manifest, current, job):
    if (manifest.get('scheduler') == 'slurm' and current.get('completion_source') == 'sacct'
            and current.get('scheduler_state') in slurm.TERMINAL):
        elapsed = duration_seconds(current.get('elapsed'))
        if elapsed is not None:
            return elapsed, 'sacct'
    observed = attempt.receipt_elapsed(current, manifest, job)
    if observed != '未知':
        elapsed = float(observed.removesuffix(' 秒'))
        if math.isfinite(elapsed) and elapsed >= 0:
            return elapsed, 'program_receipts'
    return None, None


def timings(cfg, name=None):
    grouped = defaultdict(list)
    unknown = []
    for path, record in _records(cfg, name):
        identity = dict(study_id=path.parent.parent.name, attempt_id=path.name)
        if record is None:
            unknown.append(dict(identity, reason='invalid_local_record'))
            continue
        manifest, current, job = record
        if current['state'] not in ('finished', 'fetched'):
            continue
        duration, source = _duration(manifest, current, job)
        if duration is None:
            unknown.append(dict(identity, reason='measured_elapsed_unavailable'))
            continue
        task_type, basis_scale, atoms = _timing_fields(path, manifest)
        cores = manifest.get('cores')
        key = (manifest.get('cluster', 'default'), cores if type(cores) is int and cores > 0 else None,
               task_type, basis_scale)
        grouped[key].append(dict(identity, hours=duration / 3600, source=source, n_atoms=atoms))
    reports = []
    for (cluster, cores, task, basis_scale), samples in sorted(grouped.items(), key=lambda item: str(item[0])):
        hours = [sample['hours'] for sample in samples]
        reports.append(dict(cluster=cluster, cores=cores, task_type=task, basis_scale=basis_scale,
                            sample_count=len(samples), median_hours=median(hours),
                            min_hours=min(hours), max_hours=max(hours), samples=samples))
    return dict(groups=reports, unknown=unknown)


def run(cfg, args):
    if args.command == 'backlog':
        result = backlog(cfg, args.study, archived=args.archived, needs_successor=args.needs_successor)
        if not args.json:
            for item in result['studies']:
                print(item['study_id'])
                labels = {'finished_unfetched': '已结束未取回', 'fetched_unreviewed': '已取回未完成审阅',
                          'reviewed_waiting_for_successor': '已审阅待准备后继',
                          'reviewed_without_successor': '已审阅，后继需求未知',
                          'archived': '显式历史归档', 'unknown': '证据未知'}
                for key, title in labels.items():
                    for row in item[key]:
                        hours = row.get('age_hours')
                        age = f' | {hours:.2f} 小时' if hours is not None else ''
                        if key in ('finished_unfetched', 'fetched_unreviewed',
                                   'reviewed_waiting_for_successor', 'reviewed_without_successor') and hours is None:
                            age = ' | 时长未知'
                        print(f"  {title} | {row['attempt_id']}{age}")
            return 0
    else:
        result = timings(cfg, args.study)
        if not args.json:
            for row in result['groups']:
                print(f"{row['cluster']} / {row['cores'] or '未知'} 核 / {row['task_type']} / "
                      f"{row['basis_scale'] or '未知'} | {row['sample_count']} 项 | "
                      f"中位 {row['median_hours']:.3g} 小时 | {row['min_hours']:.3g}–{row['max_hours']:.3g} 小时")
            for row in result['unknown']:
                print(f"{row['study_id']} / {row['attempt_id']} | 实测耗时未知")
            return 0
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0
