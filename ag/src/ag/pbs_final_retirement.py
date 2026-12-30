"""Confirm an exact T245 cohort once. No event lookup, authorization or capacity grant."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import time

from ag import _autonomy_store as disk, _pbs_final_evidence as evidence, approval, config
from ag import autonomy_submission as records, pbs_history_review as history, pbs_retirement as retire
from ag.pbs_retirement import _require
from ag.budget import Issue

CLAIMS = 'pbs-final-claims'
REGISTRY = 'pbs-final-retirements'
COMMITS = 'pbs-final-confirmations'
SCHEMA = 'ag-pbs-final-retirement/1'
CONFIRMATION = 'ag-pbs-final-confirmation/1'
CENSUS_SECONDS = 60


def _fresh(start):
    _require(start is not None and 0 <= time.monotonic() - start <= CENSUS_SECONDS,
             'Final retirement requires a fresh complete live census', Issue.CENSUS_STALE)


def _entries(registry):
    location = history._base() / registry
    try:
        with records._registry(registry) as store:
            reads = records._CAPTURE_READS.get()
            if reads is not None:
                reads.directory(location, store.fd)
            return set(os.listdir(store.fd))
    except FileNotFoundError:
        records._remember_absence(location)
        return set()


def _keys():
    names = _entries(REGISTRY)
    _require(names == _entries(COMMITS) == _entries(CLAIMS) and (names or not any(
        os.path.lexists(history._base() / folder) for folder in (CLAIMS, REGISTRY, COMMITS))),
        'Incomplete final retirement publication. Preserve all registries.')
    keys = {name.removesuffix('.json') for name in names}
    _require(all(retire._hex(key) for key in keys) and names == {key + '.json' for key in keys},
             'Invalid final retirement registry')
    return sorted(keys)


def guard_writer(key):
    # Even an interrupted publication must not become a new write permit.
    name = key + '.json'
    if name in _entries(CLAIMS) or name in _entries(REGISTRY) or {name, name + '.pending'} & _entries(COMMITS):
        raise ValueError('Final PBS retirement excludes further study writes')


def _bound(registry, name, path, raw):
    source = history._base() / registry / name
    with records._registry(registry) as store:
        _require(records._file_metadata(source)[0] == path.stat().st_dev
                 and records.sealed_writer_remount(store, name, raw, path, records.study_identity(path)),
                 'Final retirement lost its original APFS binding')


def _claim(key, body):
    return disk.encode(dict(schema='ag-pbs-final-claim/1', group=key, retirement_sha256=sha256(body).hexdigest()))


def _confirmation(key, body):
    stamp = records._file_metadata(history._base() / REGISTRY / (key + '.json'))
    return disk.encode(dict(schema=CONFIRMATION, group=key, retirement_sha256=sha256(body).hexdigest(),
                            retirement_file=list(stamp[1:])))


def _pair(key, path, *, pending=False, expected=None):
    name = key + '.json'
    token = name + '.pending' if pending else name
    raw = records._read_file(history._base() / REGISTRY / name)
    commit = records._read_file(history._base() / COMMITS / token)
    _require((expected is None or raw == expected) and commit == _confirmation(key, raw),
             'Final retirement confirmation differs from its original')
    claim = records._read_file(history._base() / CLAIMS / name)
    _require(claim == _claim(key, raw), 'Final retirement claim differs')
    _bound(CLAIMS, name, path, claim)
    _bound(REGISTRY, name, path, raw)
    _bound(COMMITS, token, path, commit)
    data = disk.decode(raw)
    records._fields(data, {'schema', 'proposal', 'proposal_sha256', 'sealed_at', 'quote'}, 'final retirement')
    proposal = data['proposal']
    records._fields(proposal, {'evidence', 'inventory', 'active'}, 'final retirement proposal')
    _require(raw == disk.encode(data) and data['schema'] == SCHEMA
             and data['proposal_sha256'] == approval.digest(proposal)
             and isinstance(data['quote'], str) and data['quote'].strip()
             and approval.timestamp(data['sealed_at']) <= datetime.now(timezone.utc)
             and proposal['evidence']['group'] == key and isinstance(proposal['inventory'], list)
             and proposal['inventory'] == sorted(set(proposal['inventory']))
             and all(retire._hex(item) for item in proposal['inventory'])
             and isinstance(proposal['active'], dict)
             and set(proposal['active']) == set(proposal['evidence']['sites'])
             and all(isinstance(jobs, list) for jobs in proposal['active'].values()),
             'Invalid final retirement proof')
    return proposal, raw


def _recheck(cfg, group, raw):
    path = Path(group['study_path'])
    key = group['group']
    record, anchor = retire._load(key)
    source = history._base() / retire.REGISTRY / (key + '.json')
    _require(sha256(anchor).hexdigest() == group['retirement_sha256']
             and list(records._file_metadata(source)[1:]) == group['retirement_file']
             and retire._sites(cfg, record['proposal']['scope']) == group['sites']
             and history._identity(records.study_identity(path.parent, apfs=True)) == group['root']
             and history._identity(records.study_identity(path, apfs=True)) == group['identity'],
             'Final retirement origin changed during verification')
    _pair(key, path, expected=raw)
    evidence.recheck_metadata(group, record['proposal']['scope'])


class VerifiedGroups:
    """One accounting read only. No process cache and no quantities supplied by the proof."""

    def __init__(self, cfg, verifier, *, diagnostic, target=None):
        self.cfg = cfg
        self.groups = {}
        self.members = set()
        self.verifier = verifier
        self.active_since = None
        keys = _keys()
        if keys or target is not None or isinstance(verifier, retire.RoutineVerifier):
            retire.require_verifier(cfg, verifier, diagnostic, target)
        if not keys:
            return
        if not diagnostic:
            if target is None:
                _require(not verifier.consumed, 'Final PBS retirement census was already used')
                verifier.consumed = True
            self.active_since = verifier.census_started
            _fresh(self.active_since)
        minimum = set()
        for key in keys:
            group, _ = evidence.inspect(cfg, key, verifier)
            path = Path(group['study_path'])
            proposal, raw = _pair(key, path)
            _require(disk.encode(group) == disk.encode(proposal['evidence']),
                     'Final retirement evidence changed')
            minimum.update(proposal['inventory'])
            self.groups[key] = group, raw
            attempts = (verifier.exclusions(group) if target is not None else
                        [job['attempt'] for job in group['jobs']] + group['prepared'])
            self.members.update(path / 'attempts' / aid for aid in attempts)
        observed = evidence.inventory(cfg, {key: group for key, (group, _) in self.groups.items()})
        _require(minimum <= set(observed), 'Original PBS location or registry entry disappeared or changed')

    def verify(self):
        if self.groups:
            _require(set(_keys()) == set(self.groups), 'Final retirement set changed during accounting')
            for group, raw in self.groups.values():
                _recheck(self.cfg, group, raw)
            if self.active_since is not None:
                _require(self.verifier.consumed and not self.verifier.offline
                         and self.verifier.census_started == self.active_since
                         and all(self.verifier.matches_origin(key, group['retirement_sha256'])
                                 for key, (group, _) in self.groups.items()),
                         'Final retirement census changed during accounting')
                _fresh(self.active_since)


def _publish(cfg, key, proposal, body, started):
    """Claim first. No valid commit name until all readbacks have passed."""
    path = Path(proposal['evidence']['study_path'])
    name, pending = key + '.json', key + '.json.pending'
    identity = records.study_identity(path)
    # Keep a permanent writer exclusion separate from both proof files.
    with records._registry(CLAIMS, create=True) as claims:
        records._publish_study_record(claims, name, _claim(key, body), path, identity)
    with records._registry(REGISTRY, create=True) as proofs, records._registry(COMMITS, create=True) as commits:
        records._publish_study_record(proofs, name, body, path, identity)
        records._publish_study_record(commits, pending, _confirmation(key, body), path, identity)
        with records._capture_reads() as reads:
            reads.directory(history._base() / REGISTRY, proofs.fd)
            reads.directory(history._base() / COMMITS, commits.fd)
            _pair(key, path, pending=True, expected=body)
            group, original = evidence.inspect(cfg, key, retire.Verifier(cfg, offline=True))
            observed = evidence.inventory(cfg, {key: group}, publishing=True)
            _require(disk.encode(group) == disk.encode(proposal['evidence']) and observed == proposal['inventory'],
                     'Final retirement evidence changed during publication')
        _pair(key, path, pending=True, expected=body)
        _fresh(started)
        # link is exclusive. A crash before the final unlink leaves a pending
        # name and link count two, both independently invalid on every read.
        before = os.stat(pending, dir_fd=commits.fd, follow_symlinks=False)
        os.link(pending, name, src_dir_fd=commits.fd, dst_dir_fd=commits.fd, follow_symlinks=False)
        os.fsync(commits.fd)
        for token in (pending, name):
            now = os.stat(token, dir_fd=commits.fd, follow_symlinks=False)
            _require(os.path.samestat(before, now) and now.st_nlink == 2
                     and now.st_mtime_ns == before.st_mtime_ns and now.st_size == before.st_size,
                     'Final retirement confirmation changed during activation')
        evidence.recheck_metadata(group, original['scope'])
        _fresh(started)
        os.unlink(pending, dir_fd=commits.fd)
        os.fsync(commits.fd)


def review(cfg, key, *, seal=None, quote=None):
    """Read-only preview or exact confirmation. Both use fixed remote read probes outside the mutex."""
    _require(retire._hex(key) and (seal is None) == (quote is None)
             and (seal is None or retire._hex(seal) and isinstance(quote, str) and quote.strip()),
             'Supply an exact T245 group and pair the reviewed digest with the owner statement')
    with records._capture_reads() as reads:
        _keys()
        group, original = evidence.inspect(cfg, key, retire.Verifier(cfg, offline=True))
        locations = evidence.inventory(cfg, {key: group}, publishing=True)
        scope, sites = original['scope'], group['sites']
        transports = retire._transports(cfg, sites)
        terminal = retire._terminal_evidence(cfg, scope, transports)
        _require(disk.encode(terminal) == disk.encode(original['terminal']),
                 'Live terminal receipts differ from the original PBS retirement')
        started = time.monotonic()
        active = retire._census(cfg, scope, sites, original['assertions'], transports,
                                publishing=True, check_resources=True)
        proposal = dict(evidence=group, inventory=locations, active=active)
        digest = approval.digest(proposal)
    _fresh(started)
    if seal is not None:
        _require(seal == digest, 'Reviewed final retirement digest differs from fresh evidence')
        from ag.locks import study_operations
        with study_operations([group['study_path']], independent=True), records.machine_lock(create=False):
            reads.verify()
            _fresh(started)
            body = disk.encode(dict(schema=SCHEMA, proposal=proposal, proposal_sha256=digest,
                                    quote=quote, sealed_at=datetime.now(timezone.utc).isoformat()))
            try:
                _publish(cfg, key, proposal, body, started)
            except FileExistsError:
                raise
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise ValueError('Final retirement publication unverified. Preserve all originals. '
                                 'Do not replace or retry.') from exc
    return dict(proposal=proposal, proposal_sha256=digest, sealed=seal is not None, action_permitted=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--group', required=True, help='Exact existing APFS-bound T245 retirement key')
    parser.add_argument('--seal-sha256')
    parser.add_argument('--quote', help='Verbatim owner review of this proposal digest')
    args = parser.parse_args()
    try:
        result = review(config.load_config(), args.group, seal=args.seal_sha256, quote=args.quote)
        print(json.dumps(result, sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
        parser.exit(1, f'{exc}\n')


if __name__ == '__main__':
    main()
