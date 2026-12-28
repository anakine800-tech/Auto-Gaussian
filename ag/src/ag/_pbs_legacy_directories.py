"""Recover only PBS directory reads from original producer bytes and native file events.

The optional local index contains event numbers as lookup hints. No facts, device
translations, resource totals or approval decisions can be supplied by it.
"""
from contextlib import ExitStack
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import stat

from ag import _autonomy_store as disk, _study_directory, approval, study
from ag._pbs_legacy_events import _DarwinEvents, volume_path


def _require(value):
    if not value:
        raise ValueError('Original PBS directory evidence is missing or inconsistent')


def _hash(raw):
    return sha256(raw).hexdigest()


class _MissingOriginalEvent(ValueError):
    """A successful native lookup returned none of a single object's events."""


class LegacyDirectories:
    def __init__(self, reads, *, collect=False, index_bytes=None, retirement=None):
        from ag.autonomy_submission import _read_file
        self.reads = reads
        self.by_study = {}
        self.closed_history = None
        self.kernel_bounds = {}
        self.stream_volume = None
        self.lookup = None
        self.system = None
        self.installed = not collect and index_bytes is None
        self.collect = collect
        self.retirement = retirement
        if collect:
            self.lookup = {}
            self.system = _DarwinEvents()
            return
        if index_bytes is None:
            index = Path.home() / '.config/ag/pbs-legacy-event-index.json'
            try:
                index_bytes = _read_file(index)
            except FileNotFoundError:
                return
        self.lookup = self._parse_index(index_bytes)
        self.system = _DarwinEvents()

    @staticmethod
    def _parse_index(index_bytes):
        """Validate lookup hints without opening an event stream."""
        from ag.autonomy_submission import _json
        data = _json(index_bytes)
        _require(isinstance(data, dict) and set(data) == {'schema', 'events'}
                 and data['schema'] == 'ag-pbs-directory-event-index/1' and isinstance(data['events'], dict))
        for key, ids in data['events'].items():
            _require(isinstance(key, str) and len(key) == 64 and isinstance(ids, list)
                     and ids and all(type(i) is int and 1 < i < 2**64 - 1 for i in ids)
                     and ids == sorted(set(ids)))
        return data['events']

    def matches(self, path, record, raw, source, live):
        if self.lookup is None or 'apfs_directory_sha256' not in live:
            return False
        group = (path, record['study_device'])
        if group not in self.by_study:
            try:
                self.by_study[group] = self._originals(path, live, record['study_device'])
            except (KeyError, IndexError, TypeError, UnicodeError) as exc:
                raise ValueError('Malformed historical PBS evidence') from exc
        accepted = self.by_study[group]
        return accepted.get(source) == (_hash(raw), record['study_device'])

    def _historical_time(self, path, event, stamp):
        # FSEvents dates bound archive segments; event order is always the
        # actual per-device ID. A recently rewritten artifact cannot date its
        # old kernel event by editing application timestamps or its birth time.
        device = path.stat().st_dev
        day = int(stamp // 86400)
        key = (device, day)
        if key not in self.kernel_bounds:
            self.kernel_bounds[key] = (self.system.get_id(device, (day - 1) * 86400),
                                       self.system.get_id(device, (day + 2) * 86400))
        lo, hi = self.kernel_bounds[key]
        _require(0 < lo < event <= hi)

    def _volume(self, fd):
        _require(not os.fstatvfs(fd).f_flag & os.ST_RDONLY)
        values = _study_directory._attributes(fd, 0, _study_directory._VOL_INFO | _study_directory._VOLUME_UUID, '16s')
        _require(values and len(values) == 1 and isinstance(values[0], bytes) and values[0] != bytes(16))
        return os.fstat(fd).st_dev, values[0]

    def _same_volume(self, fd):
        _require(self._volume(fd) == self.stream_volume)

    def _read_original(self, path):
        from ag.autonomy_submission import _fingerprint
        parent = disk.directory(path.parent)
        try:
            with os.fdopen(disk.Store(parent).open(path.name, os.O_RDONLY), 'rb') as handle:
                self._same_volume(handle.fileno())
                before = _fingerprint(os.fstat(handle.fileno()))
                raw = handle.read()
                self.reads.remember(path, before, _fingerprint(os.fstat(handle.fileno())), raw)
                return raw
        finally:
            os.close(parent)

    def _events(self, scope, paths):
        """Look up only exact current objects. Keep their fd observations in the T229 receipt."""
        result = {}
        native = {}
        ids_by_path = {}
        times = []
        with ExitStack() as stack:
            watch = disk.directory(scope)
            stack.callback(os.close, watch)
            self._same_volume(watch)
            watch_name, dev = volume_path(watch)
            _require(dev == self.stream_volume[0])
            for path in set(paths):
                ids = self.lookup.get(_hash(os.fsencode(path)))
                _require(self.collect or ids is not None)
                with ExitStack() as opened:
                    if path == scope:
                        fd = watch
                    else:
                        parent = disk.directory(path.parent)
                        opened.callback(os.close, parent)
                        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                        opened.callback(os.close, fd)
                    self._same_volume(fd)
                    info = os.fstat(fd)
                    _require(stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                    if self.collect:
                        times.extend((info.st_birthtime, info.st_ctime))
                    name, device = volume_path(fd)
                    _require(device == dev and (name == watch_name or name.startswith(watch_name + '/')))
                    if stat.S_ISDIR(info.st_mode):
                        self.reads.directory(path, fd)
                    else:
                        from ag.autonomy_submission import _fingerprint
                        stamp = _fingerprint(info)
                        self.reads.remember(path, stamp, stamp)
                native[name] = info.st_ino
                ids_by_path[name] = (path, ids)
            if not ids_by_path:
                return result
            if self.collect:
                one_birth = set(paths) == {scope}
                events = self.system.read(watch_name, dev, min(times) - 86400, max(times) + 86400,
                                          native, first_birth=one_birth)
            else:
                targets = {(name, i) for name, (_, ids) in ids_by_path.items() for i in ids}
                hints = [i for _, i in targets]
                events = self.system.read_ids(watch_name, dev, min(hints) - 1, max(hints), native, targets=targets)
        for name, event, flags in events:
            path, ids = ids_by_path[name]
            if self.collect or event in ids:
                result.setdefault(path, []).append((event, flags))
        # Positive events only. The index cannot turn missing history into evidence.
        for path, ids in ids_by_path.values():
            observed = {i for i, _ in result.get(path, ())}
            if self.collect:
                if observed:
                    self.lookup[_hash(os.fsencode(path))] = sorted(observed)
            else:
                if set(ids) != observed:
                    # Only a complete, empty single-directory lookup can signal
                    # expiry. A conflicting or partial result stays an error.
                    missing = not events and len(ids_by_path) == len(ids) == 1 and path == scope
                    error = _MissingOriginalEvent if missing else ValueError
                    raise error(f'Original PBS history did not return {len(set(ids) - observed)} indexed events')
        return result

    @staticmethod
    def _one(events, path, flag):
        ids = [i for i, f in events.get(path, ()) if f & flag]
        _require(len(ids) == 1)
        return ids[0]

    def _directory_entry(self, path, *, root=False):
        with ExitStack() as stack:
            parent = disk.directory(path.parent)
            stack.callback(os.close, parent)
            fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, fd)
            if root:
                self.stream_volume = self._volume(fd)
            self._same_volume(fd)
            self.reads.directory(path, fd)
            stamp = os.fstat(fd)
            _require(_study_directory.apfs_object_digest(fd, stamp.st_ino) is not None)
            # Darwin ATTR_CMN_CRTIME | PARENTID | ADDEDTIME. A normal cross-parent
            # rename updates date-added. It is settable, so the independent original
            # operation must also bound the kernel ctime, which cannot be backdated.
            fields = _study_directory._attributes(fd, 0x200 | 0x04000000 | 0x10000000, 0, 'qqQqq')
            _require(fields and fields[:2] == fields[3:] and fields[2] == os.fstat(parent).st_ino)
            return stamp

    def _needs_recovery(self, source, record, raw, live, old_device):
        if record['study_device'] != old_device:
            return False
        with ExitStack() as stack:
            directory = disk.directory(source.parent)
            stack.callback(os.close, directory)
            fd = disk.Store(directory).open(source.name, os.O_RDONLY)
            stack.callback(os.close, fd)
            seal = _study_directory.matches_binding(fd, raw, live['apfs_directory_sha256'])
            _require(seal is not False)
            return seal is None

    def _originals(self, path, live, old_device):
        from ag.autonomy_submission import _json, _read_file
        root = path.parent
        self._directory_entry(root, root=True)
        leaf = self._directory_entry(path)
        try:
            parent_birth = self._one(self._events(root, [root]), root, 0x100)
        except _MissingOriginalEvent as error:
            # Only a missing parent birth may enter the independent closed-tree
            # review. Partial histories, contradictory events and native errors
            # keep their original meaning. No fallback for index creation.
            if not self.installed or self.retirement is None:
                raise
            from ag.pbs_history_review import reviewed_originals
            return reviewed_originals(self, path, live, old_device, error)
        # A second lookup cannot both confirm and lack the same root birth.
        _require(self.closed_history is None)
        machine = Path.home() / '.config/ag'
        bucket = machine / 'manual-writers' / live['study_key']
        bucket_fd = disk.directory(bucket)
        try:
            self.reads.directory(bucket, bucket_fd)
            names = os.listdir(bucket_fd)
        finally:
            os.close(bucket_fd)
        claims = sorted(bucket / n for n in names if n.endswith('.claim.json'))
        machine_files, objects, original = [], [path], {}
        pairs = []
        for source in claims:
            raw = _read_file(source)
            claim = _json(raw)
            if not self._needs_recovery(source, claim, raw, live, old_device):
                continue
            _require(raw == self._read_original(source))
            writer = claim['writer_id']
            _require(isinstance(writer, str) and len(writer) == 32 and source.name == writer + '.claim.json'
                     and claim['study_path'] == str(path) and claim['study_key'] == live['study_key']
                     and claim['study_inode'] == live['study_inode'] and type(claim['study_device']) is int)
            complete = bucket / (writer + '.complete.json')
            completion = _json(self._read_original(complete))
            _require(completion['writer_id'] == writer and completion['claim_sha256'] == _hash(raw)
                     and completion['finished_at'] >= claim['started_at'])
            machine_files.extend([source, complete])
            original[source] = (_hash(raw), claim['study_device'])
            pairs.append((source, complete, claim, completion))
        latest_original_close = max((r[3]['finished_at'] for r in pairs), default=0)
        operations = []
        for source, complete, claim, completion in pairs:
            targets = []
            if claim.get('action') == 'submit':
                for aid in claim['attempt_ids']:
                    sub = path / 'attempts' / study.identifier(aid) / 'submission.json'
                    if os.path.lexists(sub):
                        submission = _json(self._read_original(sub))
                        auth = submission['authorization']
                        if auth.get('method') == 'approval':
                            approval_id = study.identifier(auth['approval_id'])
                            used = path / 'approvals' / (approval_id + '.used')
                            self._submission(path, sub, used, aid)
                            targets.append((sub, used, aid))
                            objects.extend([sub, used])
            if claim.get('action') == 'snapshot':
                for aid in claim['attempt_ids']:
                    snapshots = path / 'attempts' / study.identifier(aid) / 'snapshots'
                    if not os.path.lexists(snapshots):
                        from ag.autonomy_submission import _remember_absence
                        _remember_absence(snapshots)
                        continue
                    fd = disk.directory(snapshots)
                    try:
                        self.reads.directory(snapshots, fd)
                        names = os.listdir(fd)
                    finally:
                        os.close(fd)
                    for name in names:
                        folder = snapshots / name
                        meta = folder / 'snapshot.json'
                        if name.startswith('.') and not os.path.lexists(meta):
                            continue  # Atomic staging is outside the published snapshot collection.
                        captured = self._snapshot(folder, meta, aid)
                        if captured > latest_original_close:
                            continue  # This verified snapshot postdates the entire old cohort.
                        targets.append((folder, meta, aid))
                        objects.extend([folder, meta])
            operations.append((source, complete, claim, completion, targets))
        owned = path / 'autonomy/state.json'
        globals_here, global_events = self._globals(machine, live, old_device)
        bound_ownership = any(source.parent.name == 'autonomy-reservations' for source in globals_here)
        if bound_ownership:
            objects.extend([path / 'journal.jsonl', path / 'study.md', path / 'autonomy/journal.jsonl', owned])
        evidence = self._events(path, objects)
        birth = self._one(evidence, path, 0x100)
        _require(parent_birth < birth and all(birth < event for event in global_events))
        writes = self._events(bucket, machine_files)
        deadlines, status_tied, attributed = [], False, set()
        for source, complete, claim, completion, targets in operations:
            lo, hi = self._one(writes, source, 0x100), self._one(writes, complete, 0x100)
            _require(birth < lo < hi)
            self._historical_time(source, lo, source.stat().st_ctime)
            self._historical_time(complete, hi, complete.stat().st_ctime)
            if claim.get('action') == 'status':
                status_tied |= any(lo < i < hi and f & 0x1000 for i, f in evidence.get(path / 'journal.jsonl', ()))
            members = set()
            for first, second, aid in targets:
                if claim['action'] == 'submit':
                    left, right = self._one(evidence, second, 0x100), self._one(evidence, first, 0x100)
                else:
                    left, right = self._one(evidence, first, 0x800), self._one(evidence, second, 0x1000)
                # The same Attempt can have successive snapshots. A writer may
                # also finish before dispatch, leaving no in-window product.
                start = int(claim['started_at'] * 10**9)
                end = int(completion['finished_at'] * 10**9)
                if not (lo < left < hi or lo < right < hi):
                    produced = (int(datetime.fromisoformat(_json(self._read_original(second))['created_at']).timestamp() * 10**9)
                                if claim['action'] == 'snapshot' else first.stat().st_ctime_ns)
                    _require(not start <= produced <= end)
                    continue
                _require(lo < left < right < hi and aid not in members and first not in attributed)
                members.add(aid)
                attributed.add(first)
                _require(start <= source.stat().st_ctime_ns <= end)
                if claim['action'] == 'submit':
                    created = [first, second]
                    inputs = [first.parent / 'manifest.json', second.with_suffix('.json')]
                else:
                    metadata = _json(self._read_original(second))
                    created = [first, second, first / metadata['file']]
                    inputs = [first.parent.parent / 'manifest.json', first.parent.parent / 'submission.json']
                    _require(start <= int(datetime.fromisoformat(metadata['created_at']).timestamp() * 10**9) <= end)
                _require(all(start <= item.stat().st_ctime_ns <= end for item in created)
                         and all(item.stat().st_ctime_ns <= end for item in inputs))
                deadlines.append(start)
        if bound_ownership:
            _require(status_tied and globals_here)
            deadlines.append(self._published(path, evidence, globals_here))
        if self.retirement is not None and deadlines and leaf.st_ctime_ns > max(deadlines):
            # Retirement applies only to a closed manual writer cohort whose other
            # original evidence passed. It cannot release autonomous ownership.
            _require(not globals_here)
            submissions = {item.parent.name for item in attributed if item.name == 'submission.json'}
            self.retirement(path, live, original, submissions)
        else:
            _require(deadlines and leaf.st_ctime_ns <= max(deadlines))
        original.update(globals_here)
        return original

    def _submission(self, path, submission, used, aid):
        from ag.autonomy_submission import _json
        record = _json(self._read_original(submission))
        manifest = self._read_original(submission.parent / 'manifest.json')
        m, consumed = _json(manifest), _json(self._read_original(used))
        auth = record['authorization']
        permitted = _json(self._read_original(used.with_suffix('.json')))
        _require(record['attempt_id'] == m['attempt_id'] == aid and m['study_id'] == path.name
                 and record['manifest_sha256'] == _hash(manifest)
                 and permitted['id'] == consumed['id'] == auth['approval_id']
                 and permitted['study_id'] == path.name and aid in consumed['attempts']
                 and consumed['record_sha256'] == auth['record_sha256'] == approval.digest(permitted)
                 and any(row['attempt_id'] == aid and row['bundle_sha256'] == m['bundle_sha256']
                         for row in permitted['attempts']))

    def _snapshot(self, folder, metadata, aid):
        from ag import remote, submission
        from ag.autonomy_submission import _json
        meta = _json(self._read_original(metadata))
        target = folder.parent.parent
        raw_manifest = self._read_original(target / 'manifest.json')
        manifest = _json(raw_manifest)
        binding = _json(self._read_original(target / 'submission.json'))
        _require(meta['schema'] == 'ag-log-snapshot/1'
                 and meta['attempt_id'] == binding['attempt_id'] == manifest['attempt_id'] == aid
                 and binding['manifest_sha256'] == _hash(raw_manifest)
                 and meta['cluster'] == binding['cluster'] == manifest.get('cluster', 'default')
                 and meta['job_id'] == submission.raw_job(manifest, binding['job_id'])
                 and meta['file'] == remote.output_names(manifest)[0])
        at = datetime.fromisoformat(meta['created_at'])
        _require(at.utcoffset() is not None and at.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') == folder.name)
        payload = self._read_original(folder / meta['file'])
        size, limit = meta['remote_size'], meta['max_bytes']
        _require(type(size) is int and size >= 0 and type(limit) is int and limit > 0
                 and type(meta['read_bytes']) is int and len(payload) == meta['read_bytes'] == min(size, limit)
                 and meta['truncated'] is (size > limit) and meta['sha256'] == _hash(payload))
        return at.timestamp()

    def _globals(self, machine, live, old_device):
        from ag.autonomy_submission import _json, _read_file
        result, global_events = {}, []
        for name in ('autonomy-studies', 'autonomy-reservations'):
            scope = machine / name
            try:
                fd = disk.directory(scope)
            except FileNotFoundError:
                continue
            try:
                self.reads.directory(scope, fd)
                files = [scope / n for n in os.listdir(fd)]
            finally:
                os.close(fd)
            members = []
            for source in files:
                raw = _read_file(source)
                item = _json(raw)
                if item['study_key'] != live['study_key']:
                    continue
                if not self._needs_recovery(source, item, raw, live, old_device):
                    continue
                _require(raw == self._read_original(source))
                _require(item['study_inode'] == live['study_inode'])
                members.append(source)
                result[source] = (_hash(raw), item['study_device'])
            events = self._events(scope, members)
            for source in members:
                event = self._one(events, source, 0x100)
                global_events.append(event)
                self._historical_time(source, event, source.stat().st_ctime)
        return result, global_events

    def _published(self, path, evidence, globals_here):
        finish_ns = self._publication_records(path, globals_here)
        document = path / 'study.md'
        state = path / 'autonomy/state.json'
        journal = path / 'autonomy/journal.jsonl'
        publication = self._one(evidence, document, 0x800)
        self._historical_time(document, publication, document.stat().st_ctime)
        self._historical_time(state, self._one(evidence, state, 0x800), state.stat().st_ctime)
        _require(any(publication < i < self._one(evidence, state, 0x800)
                     for i, f in evidence[journal] if f & 0x1000))
        return finish_ns

    def _publication_records(self, path, globals_here):
        # Independently replay the journal and verify the original published
        # summary and kernel times, including when checking a closed history.
        from ag import autonomy
        from ag.autonomy_submission import _json, _load_state
        current = _load_state(path, {}, readonly=True)
        _require(current['phase'] == 'ended' and current['lease'] is None)
        consumed = {item['ownership_sha256'] for item in current['submissions'].values()}
        reservations = {sha for p, (sha, _) in globals_here.items() if p.parent.name == 'autonomy-reservations'}
        _require(reservations and reservations <= consumed)
        journal = path / 'autonomy/journal.jsonl'
        raw_events = self._read_original(journal).splitlines(keepends=True)
        events = [_json(line) for line in raw_events]
        _require([e['op'] for e in events[-3:]] == ['update', 'finish', 'end'])
        prefix = None
        for event in events[:-2]:
            prefix = autonomy.apply(prefix, event)
        previous = dict(state=prefix, seq=events[-3]['seq'], journal_sha256=_hash(raw_events[-3]))
        document = path / 'study.md'
        raw = self._read_original(document)
        _require(study._summary_render(raw, previous) == raw)
        state = path / 'autonomy/state.json'
        leaf_ns, published_ns = path.stat().st_ctime_ns, document.stat().st_ctime_ns
        finish_ns = int(events[-2]['at'] * 10**9)
        end_ns = int(events[-1]['at'] * 10**9)
        _require(int(events[-3]['at'] * 10**9) <= published_ns <= leaf_ns <= finish_ns <= end_ns
                 <= journal.stat().st_ctime_ns <= state.stat().st_ctime_ns)
        return finish_ns
