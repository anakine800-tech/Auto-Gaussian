"""Private, read-only evidence from the original index install and an independent cutover."""
from calendar import timegm
from hashlib import sha256
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import time
from urllib.parse import unquote, urlsplit
from uuid import UUID

from ag import _autonomy_store as disk, approval, config
from ag import autonomy_submission as records, pbs_history_review as history
from ag.pbs_retirement import _hex, _require


def _ns(stamp):
    parsed = approval.timestamp(stamp)
    return timegm(parsed.utctimetuple()) * 10**9 + parsed.microsecond * 1000


def _decompress(handle):
    """Only the installed decompressor, with a fixed invocation and no archive-supplied names."""
    deadline = time.monotonic() + 20
    tool = Path(sys.base_prefix) / 'bin' / 'zstd'
    result = bytearray()
    with subprocess.Popen([str(tool), '-dcq', '-M64MB'], stdin=handle, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env={}) as proc:
        try:
            with selectors.DefaultSelector() as poll:
                poll.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    left = deadline - time.monotonic()
                    _require(left > 0 and poll.select(left), 'Install archive decompression timed out')
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    result.extend(chunk)
                    _require(len(result) <= 96 * 1024**2, 'Install archive exceeds output bound')
            _require(proc.wait(timeout=max(0, deadline - time.monotonic())) == 0,
                     'Install archive could not be decompressed')
        except BaseException:
            if proc.poll() is None:
                proc.kill()
            raise
    return result


def _uuid(value):
    return isinstance(value, str) and value == str(UUID(value))


def _event(line, digest, count):
    row = disk.decode(line)
    if not isinstance(row, dict) or row.get('type') != 'event_msg':
        return
    payload = row.get('payload')
    if not isinstance(payload, dict) or payload.get('type') != 'item_completed':
        return
    item = payload['item']
    if not isinstance(item, dict) or item.get('type') != 'CommandExecution':
        return
    argv = item['command']
    if not any('ag.pbs_legacy_index' in arg and '--install' in arg for arg in argv):
        return
    cwd = Path(unquote(urlsplit(item['cwd']).path, errors='strict'))
    command = f"'{cwd / '.venv/bin/python'}' -B -m ag.pbs_legacy_index --install {digest}"
    start, end = payload['started_at_ms'], payload['completed_at_ms']
    _require(cwd.is_absolute() and cwd.as_uri() == item['cwd'] and '..' not in cwd.parts
             and not any(c in str(cwd) for c in "'\n\r\x00")
             and argv == ['/bin/zsh', '-lc', command]
             and item['source'] == 'unified_exec_startup' and item['status'] == 'completed'
             and type(item['exit_code']) is int and item['exit_code'] == 0
             and item['id'].startswith('exec-') and _uuid(item['id'][5:])
             and _uuid(payload['thread_id']) and _uuid(payload['turn_id'])
             and type(start) is int and type(end) is int and 0 < start < end
             and abs(_ns(row['timestamp']) - end * 10**6) <= 10**6, 'Unverified install execution')
    result = disk.decode(item['aggregated_output'])
    records._fields(result, {'indexed_objects', 'installed', 'placements', 'sha256'}, 'index install output')
    _require(type(result['indexed_objects']) is int and result['indexed_objects'] == count
             and result['sha256'] == digest and result['installed'] is True
             and type(result['placements']) is int and result['placements'] >= 0,
             'Install result differs from index')
    return dict(start_ms=start, end_ms=end, execution_sha256=sha256(line).hexdigest())


def _execution(contents, digest, count):
    # Never include archive text or parser diagnostics in the result.
    try:
        _require(contents.endswith(b'\n'), 'Incomplete execution archive')
        event = None
        for line in contents.splitlines():
            _require(len(line) <= 1024**2, 'Oversize execution record')
            candidate = _event(line, digest, count)
            if candidate:
                _require(not event, 'Ambiguous install execution')
                event = candidate
        _require(event, 'No matching execution')
        return event
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        raise ValueError('Expected one verified original index installation') from None


def installation(path, evidence, digest, count, birth, changed, sealed, saved=None):
    """Read exactly the chosen archive. Routine account reads never decompress it."""
    _require(path.is_absolute() and '..' not in path.parts and path.name.endswith(('.jsonl.zst', '.jsonl')),
             'Expected the original execution archive')
    parent = disk.directory(path.parent)
    try:
        with os.fdopen(disk.Store(parent).open(path.name, os.O_RDONLY), 'rb') as handle:
            fd = handle.fileno()
            evidence._same_volume(fd)
            before = records._fingerprint(os.fstat(fd))
            _require(0 < before[4] <= 32 * 1024**2 and changed < before[-1] < sealed,
                     'Invalid installation archive age or size')
            raw = handle.read(before[4] + 1)
            _require(len(raw) == before[4], 'Install archive length changed')
            if saved is None:
                handle.seek(0)
                content = _decompress(handle) if path.suffix == '.zst' else raw
                event = _execution(content, digest, count)
            else:
                event = saved['execution']
            evidence.reads.remember(path, before, records._fingerprint(os.fstat(fd)))
    finally:
        os.close(parent)
    records._fields(event, {'start_ms', 'end_ms', 'execution_sha256'}, 'historical install execution')
    _require(type(event['start_ms']) is int and type(event['end_ms']) is int and _hex(event['execution_sha256'])
             and 0 < event['start_ms'] * 10**6 < birth <= changed < event['end_ms'] * 10**6 <= before[-1],
             'Original index is outside its exclusive install window')
    result = dict(path=str(path), file=list(before[1:]), sha256=sha256(raw).hexdigest(), execution=event)
    _require(saved is None or disk.encode(saved) == disk.encode(result), 'Install archive original changed')
    return result


def _backup_tree(folder, read, reads):
    # Preserve the original producer's per-directory ordering. Hashing the
    # globally sorted relative paths would silently describe another snapshot.
    digest, files = sha256(), {}
    count = 0

    def visit(base, depth):
        nonlocal count
        _require(depth <= 1, 'Unexpected deployment ledger nesting')
        children = []
        for name in history._entries(base, reads):
            path = base / name
            relative = path.relative_to(folder)
            if stat.S_ISDIR(path.lstat().st_mode):
                children.append(path)
                kind = 'directory'
            else:
                data = read(path)
                files[relative] = data
                kind = sha256(data).hexdigest()
            digest.update(os.fsencode(relative) + b'\0' + os.fsencode(kind) + b'\0')
            count += 1
        for child in children:
            visit(child, depth + 1)

    visit(folder, 0)
    return files, digest.hexdigest(), count


def _manual_files(evidence, dev, at, backup, audit, totals, root):
    registry = history._base() / 'manual-writers'
    observed = {}
    for group in history._entries(registry, evidence.reads):
        _require(_hex(group), 'Malformed manual registration group')
        location = registry / group
        with disk.manual_writers(group) as store:
            _require(store is not None, 'Missing cutover writer bucket')
            evidence.reads.directory(location, store.fd)
            _, files = records._writer_group_stamp(store.fd)
        for name, stamp in files:
            path = location / name
            if stamp[-1] <= at:
                _require(stamp[0] == dev and stamp[3] == 1, 'Invalid cutover writer file')
                raw = evidence._read_original(path)
                _require(records._file_metadata(path) == stamp, 'Writer changed during cutover verification')
                observed[path.relative_to(registry)] = raw
    _require(all(observed.get(name) == raw for name, raw in backup.items()), 'Original writer set changed')
    extra = observed.keys() - backup.keys()
    _require(len(backup) == totals['original_files_verified']
             and len(extra) == totals['additional_files'] == 2 * totals['additional_matched_completions'],
             'Unaccounted deployment writer changes')
    groups = {}
    for rel, raw in observed.items():
        if not rel.name.endswith('.claim.json'):
            continue
        claim = disk.decode(raw)
        key = rel.parent.name
        writer = claim['writer_id']
        end = rel.with_name(writer + '.complete.json')
        receipt = disk.decode(observed[end])
        _require(re.fullmatch('[0-9a-f]{32}', writer) and rel.name == writer + '.claim.json'
                 and receipt['writer_id'] == writer and receipt['claim_sha256'] == sha256(raw).hexdigest()
                 and claim['study_key'] == key == history._key(claim['study_path'])
                 and Path(claim['study_path']).parent == root
                 and (rel in extra) == (end in extra)
                 and (rel not in extra or key not in evidence.lookup), 'Unpaired deployment writer')
        groups.setdefault(key, []).append(rel.name)
    _require(len(observed) == 2 * sum(map(len, groups.values())), 'Unexpected deployment writer evidence')
    audited = set()
    for row in audit['records']:
        if row['source'] != 'manual_writer_group':
            continue
        key = row['registration_group']
        _require(key in groups and key not in audited and row['stage'] == 'registered_study_verified'
                 and row['classification'] == 'verified' and row['location'] == str(registry / key)
                 and row['required_studies_root'] == str(root) and history._key(row['claimed_study_path']) == key
                 and type(row['claim_count']) is int and row['claim_count'] == len(groups[key]),
                 'Audited writer groups differ from original deployment')
        audited.add(key)
    _require(audited == groups.keys(), 'Incomplete deployment audit')
    return approval.digest(sorted([history._key(registry / p), sha256(raw).hexdigest()]
                                  for p, raw in observed.items()))


def cutover(folder, evidence, root, index_raw, changed, sealed, sites):
    _require(folder.is_absolute() and '..' not in folder.parts and re.fullmatch('cutover-[1-9][0-9]*', folder.name),
             'Select an original completed cutover')
    dev = root.stat().st_dev
    archive = folder.parent
    stamps = []
    objects = {}

    def read(path):
        fp = history._stamp(path, dev, sealed - 1)
        _require(changed < fp[-1], 'Deployment record predates installed index')
        _require(fp[0] not in objects, 'Duplicate deployment evidence object')
        objects[fp[0]] = path
        raw = evidence._read_original(path)
        _require(records._file_metadata(path) == (dev, *fp), 'Changed deployment evidence')
        stamps.append([str(path.relative_to(archive)), list(fp), sha256(raw).hexdigest()])
        return raw

    first = disk.decode(read(archive / 'before.json'))['backups']
    _require(disk.encode(first) == disk.encode(disk.decode(read(folder / 'before.json'))['backups']),
             'Deployment backup manifests disagree')
    preserved = disk.decode(read(folder / 'preserved.json'))
    start = disk.decode(read(folder / 'ledger-at-start.json'))
    done = disk.decode(read(folder / 'completed.json'))
    at = _ns(start['time'])
    totals = start['writer_registration']
    records._fields(totals, {'additional_files', 'additional_matched_completions', 'original_files_verified'},
                    'cutover counts')
    _require(all(type(n) is int and n >= 0 for n in totals.values()) and start['outstanding'] == []
             and changed < at <= _ns(done['time']) < sealed and done['studies_root'] == str(root)
             and disk.encode(totals) == disk.encode(preserved['ledger-manual-writers']),
             'Invalid deployment writer inventory')
    audited = [name for name in sites if done.get(name + '_audit') is True]
    _require(len(audited) == 1, 'Ambiguous deployment account')
    site = config.cluster_name(audited[0])
    audit = disk.decode(read(folder / (site + '-audit.json')))
    _require(audit['schema'] == 'ag-reservation-audit/1' and audit['ok'] is True
             and audit['coverage']['complete'] is True and audit['coverage']['errors'] == []
             and type(audit['failed_count']) is int and audit['failed_count'] == 0
             and isinstance(audit['records'], list)
             and not any(r['classification'] == 'refused' for r in audit['records'])
             and audit['action_permitted'] is False and audit['pbs']['scheduler_queried'] is False
             and audit['pbs']['cluster'] == site and audit['pbs']['account_sha256'] == sites[site]['account_sha256'],
             'Missing verified deployment account audit')

    for name in ('pbs-legacy-event-index.json', 'manual-writers', 'autonomy-studies', 'autonomy-reservations'):
        label = 'ledger-' + name
        source, backup = history._base() / name, archive / 'backup' / label
        summary = first[label]
        _require(summary['source'] == str(source) and summary['copy'] == str(backup),
                 'Invalid deployment source or backup location')
        if name.endswith('.json'):
            _require(read(backup) == index_raw and records._file_metadata(source)[1] not in objects
                     and summary['sha256'] == preserved[label]
                     == sha256(index_raw).hexdigest(), 'Original installed index differs from backup')
            continue
        files, digest, count = _backup_tree(backup, read, evidence.reads)
        _require(summary['sha256'] == digest and type(summary['entries']) is int and summary['entries'] == count,
                 'Original backup manifest differs from tree')
        if name == 'manual-writers':
            writers = _manual_files(evidence, dev, at, files, audit, totals, root)
        else:
            _require(preserved[label] == digest, 'Unverified autonomous deployment ledger')
            originals = {Path(f) for f in history._entries(source, evidence.reads)
                         if records._file_metadata(source / f)[-1] <= at}
            _require(files.keys() == originals and all(history._key(source / f) in evidence.lookup
                     and evidence._read_original(source / f) == data for f, data in files.items()),
                     'Missing, extra or inconsistent autonomous deployment ledger')
    _require(all(objects.get(stamp[1], path) == path for path, stamp in evidence.reads.files.items()
                 if stamp[0] == dev),
             'Deployment file aliases another source object')
    return dict(path=str(folder), ledger_sha256=approval.digest(stamps), writers_sha256=writers,
                account_sha256=sites[site]['account_sha256'], counts=totals)


def budget_rows(folder, evidence, cluster, dev, changed, sealed):
    """Compare the original independent ledger to the same entry in today's configuration."""
    name = 'budget-' + config.cluster_name(cluster) + '.json'
    label = 'ledger-' + name
    source = history._base() / name
    copy = folder.parent / 'backup' / label
    summary = disk.decode(evidence._read_original(folder / 'before.json'))['backups'][label]
    preserved = disk.decode(evidence._read_original(folder / 'preserved.json'))
    _require(summary['source'] == str(source) and summary['copy'] == str(copy),
             'Unverified historical budget locations')
    fp = history._stamp(copy, dev, sealed - 1)
    _require(fp[0] != records._file_metadata(source)[1], 'Budget backup is not an independent object')
    raw = evidence._read_original(copy)
    _require(changed < fp[-1] and sha256(raw).hexdigest() == summary['sha256'] == preserved[label],
             'Original historical budget differs')
    older = disk.decode(raw)
    current = disk.decode(evidence._read_original(source))
    _require(older['cluster'] == current['cluster'] == cluster and isinstance(older['attempts'], dict)
             and isinstance(current['attempts'], dict), 'Budget entry differs from claimed cluster')
    return older['attempts'], current['attempts'], approval.digest([fp, summary['sha256']])
