"""Reuse decoded ordinary writer pairs, never ownership or lock decisions."""
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from threading import Lock


# One old generation per study and validation mode. Keep the indexing lock
# strictly outside directory walks, validation, flock and publication.
_CACHE = OrderedDict()
_LOCK = Lock()
_MAX_GROUPS = 128
_MAX_PAIRS = 16384


class WriterAppend(ValueError):
    """An unchanged, validated group acquired only valid new writer evidence."""


@dataclass(frozen=True)
class Group:
    path: Path
    location: Path
    directory: tuple
    mode: type
    identity: tuple
    study_device: int | None


def snapshot():
    """Pin immutable entries before taking any inventories, without holding the lock over IO."""
    with _LOCK:
        return dict(_CACHE)


def select(cached, stamp):
    """Partition this full inventory. An extra release invalidates the whole pair."""
    if not cached:
        return {}, [name for name, _ in stamp[1]]
    files, pairs = cached
    changed = set()
    for name, info in stamp[1]:
        if files.get(name) != info:
            changed.add(name.partition('.')[0])
    current = dict(stamp[1])
    if not files.keys() <= current.keys():
        raise ValueError('Manual writer evidence disappeared; preserve files for inspection')
    reuse = {wid: row for wid, row in pairs.items() if wid not in changed}
    return reuse, [name for name in current if name.partition('.')[0] not in reuse]


def remember(key, stamp, rows, previous):
    # The records are internal read-only data. Never retain an active claim,
    # a human release or the result of accepting a different mount generation.
    pairs = {wid: row for wid, row in rows.items()
             if row['complete'] is not None and (key.study_device is None
                 or row['claim']['study_device'] == key.study_device)}
    if not pairs or len(pairs) > _MAX_PAIRS:
        return
    files = {name: info for name, info in stamp[1] if name.partition('.')[0] in pairs}
    with _LOCK:
        if _CACHE.get(key) is not previous:
            return  # A peer completed its scan first. Do not overwrite its generation.
        _CACHE[key] = files, pairs
        _CACHE.move_to_end(key)
        while len(_CACHE) > _MAX_GROUPS or sum(len(p) for _, p in _CACHE.values()) > _MAX_PAIRS:
            _CACHE.popitem(last=False)


def appended(before, after):
    """Only a strict extension in the original directory can be a read race."""
    # APFS also counts regular children in the directory link count.
    if (before[0][:3] != after[0][:3] or
            after[0][3] - before[0][3] not in (0, len(after[1]) - len(before[1]))):
        return ()
    current = dict(after[1])
    if any(current.get(name) != info for name, info in before[1]):
        return ()
    added = current.keys() - dict(before[1]).keys()
    if not added or not all(name.endswith(('.claim.json', '.complete.json')) for name in added):
        return ()
    writers = {name.partition('.')[0] for name in added}
    return [name for name in current if name.partition('.')[0] in writers]
