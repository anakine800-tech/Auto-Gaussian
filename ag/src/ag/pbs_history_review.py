"""Explicit closed-cohort review for expired PBS history, never an authorization.

Only the PBS account reader calls this module. The anchor is a pre-existing
APFS-bound retirement on the same studies root. It must still pass normal
verification, including fresh remote censuses at real admission. Neither the
event index nor a human statement can supply a directory identity.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import stat

from ag import _autonomy_store as disk, approval, attempt, config, study
from ag import autonomy_submission as records, pbs_retirement as retire

REGISTRY = 'pbs-closed-history'
SCHEMA = 'ag-pbs-closed-history/1'


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _key(path):
    return sha256(os.fsencode(path)).hexdigest()


def _base():
    return Path.home() / '.config/ag'


def _identity(live):
    return {k: v for k, v in live.items() if k != 'study_device'}


def _entries(path, reads):
    fd = disk.directory(path)
    try:
        reads.directory(path, fd)
        return sorted(os.listdir(fd))
    finally:
        os.close(fd)


def _stamp(path, dev, cutoff):
    fp = records._file_metadata(path)
    _require(fp[0] == dev and fp[3] == 1 and fp[-1] <= cutoff,
             'Historical evidence crossed volumes, changed, or gained another link')
    return fp[1:]


def _closed_tree(path, reads, dev, cutoff, lookup, covered):
    # Existing Attempt stores can contain internal hard links. A link outside
    # the sealed tree would let unrelated writers mutate reviewed contents.
    entries = list(retire._tree(path, reads))
    counts = Counter(row[2] for row in entries if stat.S_ISREG(row[3]))
    digest = sha256()
    for name, device, ino, mode, links, size, mtime, ctime in entries:
        _require(device == dev and ctime <= cutoff, 'Closed tree is newer than its witness or on another volume')
        digest.update(disk.encode([name, ino, mode, links, size, mtime, ctime]))
        hint = _key(path / name)
        if hint in lookup:
            covered.add(hint)
        if stat.S_ISDIR(mode):
            continue
        _require(stat.S_ISREG(mode) and counts[ino] == links, 'External hard link in closed tree')
        source = path / name
        parent = disk.directory(source.parent)
        try:
            fd = os.open(source.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, 'rb') as f:
                fp = (dev, ino, mode, links, size, mtime, ctime)
                _require(records._fingerprint(os.fstat(fd)) == fp, 'Closed file identity changed')
                content = sha256()
                for chunk in iter(lambda: f.read(1024 * 1024), b''):
                    content.update(chunk)
                _require(records._fingerprint(os.fstat(fd)) == fp, 'Closed file changed while hashing')
                digest.update(content.digest())
        finally:
            os.close(parent)
    return digest.hexdigest()


def _anchor(history, root, key):
    _require(retire._hex(key), 'Invalid retirement anchor key')
    rec, raw = retire._load(key)
    scope = rec['proposal']['scope']
    path = Path(scope['study_path'])
    identity = records.study_identity(path, apfs=True)
    _require(path.parent == root and identity.get('apfs_directory_sha256')
             and identity['study_key'] == key, 'Retirement must bind this exact APFS parent')
    source = _base() / retire.REGISTRY / (key + '.json')
    stamp = records._file_metadata(source)
    _require(stamp[0] == path.stat().st_dev and stamp[3] == 1,
             'Retirement is not an original on this volume')
    bucket = _base() / 'manual-writers' / key
    originals = {bucket / (w['id'] + '.claim.json'): (w['claim_sha256'], None) for w in scope['writers']}
    history.retirement(path, identity, originals, {j['attempt'] for j in scope['jobs']})
    return path, stamp[-1], sha256(raw).hexdigest()


def _pairs(history, path, live, old, cutoff):
    bucket = _base() / 'manual-writers' / live['study_key']
    names = _entries(bucket, history.reads)
    pairs, seen, sources, windows = [], set(), {}, {}
    snapshots, times = {}, []
    for name in names:
        if not name.endswith('.claim.json'):
            continue
        source = bucket / name
        raw = history._read_original(source)
        claim = disk.decode(raw)
        writer = claim['writer_id']
        _require(name == writer + '.claim.json' and len(writer) == 32
                 and claim['study_device'] == old and claim['study_inode'] == live['study_inode']
                 and claim['study_key'] == live['study_key'] and claim['study_path'] == str(path)
                 and history._needs_recovery(source, claim, raw, live, old),
                 'Unrelated or mixed historical writer')
        end = source.with_name(writer + '.complete.json')
        closed = history._read_original(end)
        receipt = disk.decode(closed)
        first = _stamp(source, path.stat().st_dev, cutoff)
        last = _stamp(end, path.stat().st_dev, cutoff)
        lo, hi = (int(claim['started_at'] * 1e9), int(receipt['finished_at'] * 1e9))
        digest = sha256(raw).hexdigest()
        _require(receipt['writer_id'] == writer and receipt['claim_sha256'] == digest
                 and lo <= first[-1] <= hi <= last[-1] <= cutoff
                 and _key(source) in history.lookup and _key(end) in history.lookup,
                 'Unclosed, unindexed or changed original writer')
        sources[source] = (digest, old)
        seen.update((name, end.name))
        pairs.append([writer, digest, sha256(closed).hexdigest(), first, last])
        if claim.get('action') in ('submit', 'snapshot'):
            actions = windows if claim['action'] == 'submit' else snapshots
            for aid in claim['attempt_ids']:
                actions.setdefault(study.identifier(aid), []).append((lo, hi))
        times.append(lo)
    _require(pairs and set(names) == seen, 'Historical writer registry is not exactly paired')
    return sources, windows, snapshots, approval.digest(pairs), max(times)


def _owned(history, path, live, old, cutoff):
    result, bound = {}, {}
    for kind in ('autonomy-studies', 'autonomy-reservations'):
        base = _base() / kind
        try:
            names = _entries(base, history.reads)
        except FileNotFoundError:
            records._remember_absence(base)
            continue
        for name in names:
            f = base / name
            raw = records._read_file(f)
            row = disk.decode(raw)
            if row['study_key'] != live['study_key']:
                continue
            _require(row['study_inode'] == live['study_inode'] and row['study_device'] == old
                     and _key(f) in history.lookup and history._needs_recovery(f, row, raw, live, old),
                     'Changed or unrelated autonomous record')
            _stamp(f, path.stat().st_dev, cutoff)
            digest = sha256(raw).hexdigest()
            result[f] = (digest, old)
            if kind == 'autonomy-reservations':
                bound[study.identifier(row['attempt_id'])] = digest
    if result:
        history._publication_records(path, result)
        state = records._load_state(path, {}, readonly=True)
        _require(bound and state['phase'] == 'ended' and state['lease'] is None
                 and {k: v['ownership_sha256'] for k, v in state['submissions'].items()} == bound
                 and len(result) == len(bound) + 1, 'Autonomous history is not closed and exactly accounted')
    return result, bound


def _manual(history, path, folder, record, windows):
    aid = folder.name
    sub = folder / 'submission.json'
    auth = record['authorization']
    targets = [sub, folder / '.submit-claim']
    if auth.get('method') == 'approval':
        used = path / 'approvals' / (study.identifier(auth['approval_id']) + '.used')
        history._submission(path, sub, used, aid)
        _require({_key(sub), _key(used)} <= history.lookup.keys(), 'Unindexed original submission')
        targets.append(used)
    else:
        _require(auth.get('method') == 'dialog', 'Unsupported historical authorization')
    _require(sum(all(lo <= item.stat().st_ctime_ns <= hi for item in targets)
                 for lo, hi in windows[aid]) == 1, 'Dispatch lacks an exact original writer window')


def _snapshots(history, folder, windows):
    base = folder / 'snapshots'
    if not os.path.lexists(base):
        return
    for name in _entries(base, history.reads):
        target = base / name
        meta = target / 'snapshot.json'
        occurred = int(history._snapshot(target, meta, folder.name) * 1e9)
        payload = target / disk.decode(history._read_original(meta))['file']
        _require({_key(target), _key(meta)} <= history.lookup.keys()
                 and sum(lo <= occurred <= hi and all(lo <= f.stat().st_ctime_ns <= hi
                         for f in (target, meta, payload)) for lo, hi in windows.get(folder.name, [])) == 1,
                 'Snapshot lacks an exact original writer window')


def _jobs(history, path, windows, snapshots, bound):
    outcomes, seen = [], set()
    for folder in sorted((path / 'attempts').iterdir()):
        if folder.name.startswith('.') and not folder.is_dir():
            continue
        aid = study.identifier(folder.name)
        manifest, status, job = attempt.local_record(folder)
        _snapshots(history, folder, snapshots)
        claim = folder / '.submit-claim'
        state = status['state']
        _require(manifest['attempt_id'] == aid and manifest['study_id'] == path.name,
                 'Historical Attempt identity differs')
        if job is None and state == 'prepared' and not os.path.lexists(claim):
            continue
        _require(claim.is_file() and (aid in windows) != (aid in bound),
                 'Unmatched dispatch or duplicate ownership')
        if job is None:
            # A remote-free, presubmit failure on another scheduler is retained
            # for full normal accounting. Never infer that an UNKNOWN departed.
            _require(state == 'failed_presubmit' and manifest.get('scheduler') == 'slurm'
                     and aid in windows and not os.path.lexists(folder / 'submission.json')
                     and sum(lo <= claim.stat().st_ctime_ns <= hi for lo, hi in windows[aid]) == 1,
                     'Unproven historical dispatch')
        else:
            _require(state in ('finished', 'fetched') and status.get('exit_status') is not None
                     and status.get('job_id') and not status.get('scheduler_residue'),
                     'Active or uncertain job in historical group')
            f = folder / 'submission.json'
            raw = records._read_file(f)
            record = disk.decode(raw)
            _require(record['manifest_sha256'] == sha256(records._read_file(
                folder / 'manifest.json')).hexdigest(), 'Submitted manifest changed')
            if aid in windows:
                _manual(history, path, folder, record, windows)
            else:
                _require(record['authorization']['method'] == 'autonomy-policy',
                         'Wrong autonomous submission type')
        seen.add(aid)
        outcomes.append([aid, state, job])
    _require(outcomes and set(bound) <= seen and all((path / 'attempts' / k).is_dir()
                                                    for k in set(windows) | set(snapshots)),
             'Missing historical Attempt')
    return outcomes


def _assemble(history, root, anchor_key):
    """Verify a complete, bounded historical cohort. Never assemble a partial list."""
    anchor, sealed, anchor_sha = _anchor(history, root, anchor_key)
    index = _base() / 'pbs-legacy-event-index.json'
    raw = records._read_file(index)
    dev = root.stat().st_dev
    baseline = _stamp(index, dev, sealed)
    cutoff = baseline[-1]
    _require(raw == disk.encode(dict(schema='ag-pbs-directory-event-index/1', events=history.lookup))
             and cutoff < sealed and _key(root) in history.lookup, 'Unbound or newer historical index')
    # A missing event within a surviving time window is contradictory. Never
    # recover it this way. Also require a live event service on the actual volume.
    system = history.system
    _require(system.get_id(dev, sealed / 1e9 + 1) == 0
             and system.get_id(dev, datetime.now(timezone.utc).timestamp()) > 0,
             'Historical range has not expired or the event service is unavailable')
    covered, rows, originals = {_key(root)}, [], {}
    registry = _base() / 'manual-writers'
    for key in _entries(registry, history.reads):
        if key not in history.lookup:
            continue
        _require(retire._hex(key), 'Malformed historical writer group')
        bucket = registry / key
        claims = [n for n in _entries(bucket, history.reads) if n.endswith('.claim.json')]
        _require(claims, 'Historical writer group has no claim')
        seed = disk.decode(records._read_file(bucket / claims[0]))
        path = Path(seed['study_path'])
        _require(path.parent == root and _key(path) == key and path.name == study.identifier(path.name),
                 'Unbound historical study root')
        leaf = history._directory_entry(path)
        live = records.study_identity(path, apfs=True)
        old = seed['study_device']
        _require(live.get('apfs_directory_sha256') and leaf.st_dev == dev
                 and type(old) is int and old != live['study_device'],
                 'Missing APFS identity or mixed mount generations')
        writers, windows, snapshots, pairs_hash, started = _pairs(history, path, live, old, cutoff)
        globals_here, bound = _owned(history, path, live, old, cutoff)
        if path == anchor:
            _require(not globals_here, 'Retirement cannot cover autonomous ownership')
        elif not bound:
            _require(leaf.st_ctime_ns <= started, 'Unretired study changed after its historical writer')
        else:
            _require(leaf.st_ctime_ns <= (path / 'autonomy/state.json').stat().st_ctime_ns <= cutoff,
                     'Autonomous publication changed after its last state')
        tree = _closed_tree(path, history.reads, dev, sealed if path == anchor else cutoff,
                            history.lookup, covered)
        jobs = _jobs(history, path, windows, snapshots, bound)
        sources = {**writers, **globals_here}
        originals[(path, old)] = sources
        indexed = {path, *[bucket / n for n in _entries(bucket, history.reads)], *globals_here}
        covered.update(_key(p) for p in indexed if _key(p) in history.lookup)
        rows.append(dict(study=path.name, identity=_identity(live), original_device=old,
                         pairs=len(writers), writers_sha256=pairs_hash, tree_sha256=tree,
                         jobs=jobs, autonomous=len(bound), records_sha256=approval.digest(
                             sorted([_key(p), digest] for p, (digest, _) in sources.items()))))
    _require(covered == set(history.lookup) and any(p == anchor for p, dev in originals),
             'Historical cohort does not cover the complete original index')
    return dict(anchor=anchor_key, anchor_sha256=anchor_sha, root=_key(root),
                index_sha256=sha256(raw).hexdigest(), index_identity=list(baseline), groups=rows), originals


class _Preview(retire.Verifier):
    """Used only inside the offline review command, never by submission."""

    def __init__(self, cfg, key):
        super().__init__(cfg, offline=True)
        self.key = key
        self.proposal = None


def _published(root):
    name = _key(root) + '.json'
    target = _base() / REGISTRY / name
    raw = records._read_file(target)
    value = disk.decode(raw)
    records._fields(value, {'schema', 'proposal', 'proposal_sha256', 'quote', 'sealed_at'}, 'PBS history review')
    _require(value['schema'] == SCHEMA and raw == disk.encode(value)
             and value['proposal_sha256'] == approval.digest(value['proposal'])
             and isinstance(value['quote'], str) and value['quote'].strip()
             and approval.timestamp(value['sealed_at']) <= datetime.now(timezone.utc),
             'Invalid closed history review')
    with records._registry(REGISTRY) as store:
        _require(records.sealed_writer_remount(store, name, raw, root, records.study_identity(root)),
                 'Closed history review lost its original APFS binding')
    return value['proposal']


def reviewed_originals(history, path, live, old, error):
    verifier = history.retirement
    if not isinstance(verifier, retire.Verifier):
        raise error
    if not hasattr(history, '_closed_sources'):
        preview = isinstance(verifier, _Preview)
        if preview:
            key = verifier.key
        else:
            try:
                saved = _published(path.parent)
            except FileNotFoundError:
                raise error from None
            key = saved['anchor']
        proposal, sources = _assemble(history, path.parent, key)
        if preview:
            _require(verifier.proposal is None, 'Unexpected second review root')
            verifier.proposal = proposal
        else:
            _require(disk.encode(saved) == disk.encode(proposal), 'Reviewed PBS history changed')
        history._closed_sources = sources
    _require(records.study_identity(path, apfs=True) == live
             and (path, old) in history._closed_sources, 'Unreviewed source in closed history')
    return history._closed_sources[(path, old)]


def review(cfg, anchor, *, seal=None, quote=None):
    """Offline even when publishing. Only the existing live verifier checks account state."""
    _require(retire._hex(anchor) and (seal is None) == (quote is None),
             'Supply a retirement key and pair any reviewed digest with the owner statement')
    verifier = _Preview(cfg, anchor)
    root = Path(cfg['local']['studies_root']).absolute()
    with records.machine_lock(create=False):
        # Creating the new registry changes the machine directory metadata. Finish
        # validating the original read set before our own exclusive publication.
        with records._capture_reads() as reads:
            records._read_pbs_account(cfg, reads, retirement=verifier)
        proposal = verifier.proposal
        _require(proposal and proposal['root'] == _key(root), 'No eligible expired history at this root')
        digest = approval.digest(proposal)
        if seal is not None:
            _require(seal == digest and isinstance(quote, str) and quote.strip(),
                     'Owner-reviewed historical evidence differs')
            body = disk.encode(dict(schema=SCHEMA, proposal=proposal, proposal_sha256=digest,
                                    quote=quote, sealed_at=datetime.now(timezone.utc).isoformat()))
            _require(records.study_identity(root, apfs=True).get('apfs_directory_sha256'),
                     'Missing APFS root identity')
            reads.verify()
            with records._registry(REGISTRY, create=True) as store:
                records._publish_study_record(store, _key(root) + '.json', body, root, records.study_identity(root))
            _require(_published(root) == proposal, 'Published history review does not match')
    return dict(proposal=proposal, proposal_sha256=digest, sealed=seal is not None, action_permitted=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--anchor', required=True, help='Key of an existing same-root PBS retirement')
    parser.add_argument('--seal-sha256')
    parser.add_argument('--quote', help='Verbatim owner review of this exact proposal digest')
    args = parser.parse_args()
    try:
        # The package import keeps the preview class identical under python -m.
        from ag.pbs_history_review import review as execute
        result = execute(config.load_config(), args.anchor, seal=args.seal_sha256, quote=args.quote)
        print(json.dumps(result, sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f'{exc}\n')


if __name__ == '__main__':
    main()
