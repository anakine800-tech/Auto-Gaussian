"""Verify pre-binding PBS directory origins. Never authorize, settle, dispatch or retire an Attempt."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess

from ag import _autonomy_store as disk, _pbs_cutover_evidence as evidence, approval, config
from ag import autonomy_submission as records, pbs_history_review as history, pbs_retirement as retire
from ag.pbs_final_retirement import _fresh
from ag.pbs_retirement import _hex, _require

REGISTRY = 'pbs-cutover-origins'
SCHEMA = 'ag-pbs-cutover-origin/1'
PROOF = 'origin.json'
COMMIT = 'confirmation.json'
PENDING = COMMIT + '.pending'


def _entries():
    path = history._base() / REGISTRY
    try:
        with records._registry(REGISTRY) as store:
            reads = records._CAPTURE_READS.get()
            if reads is not None:
                reads.directory(path, store.fd)
            return set(os.listdir(store.fd))
    except FileNotFoundError:
        records._remember_absence(path)
        return None


def _confirmation(raw):
    stamp = records._file_metadata(history._base() / REGISTRY / PROOF)
    return disk.encode(dict(schema='ag-pbs-cutover-confirmation/1', proof_sha256=sha256(raw).hexdigest(),
                            proof_file=list(stamp[1:])))


def _read(root, *, pending=False, expected=None):
    commit = PENDING if pending else COMMIT
    _require(_entries() == {PROOF, commit}, 'Missing or incomplete PBS directory origin publication')
    base = history._base() / REGISTRY
    body, confirmation = (records._read_file(base / name) for name in (PROOF, commit))
    _require((expected is None or body == expected) and confirmation == _confirmation(body),
             'PBS origin confirmation changed')
    with records._registry(REGISTRY) as store:
        for name, raw in ((PROOF, body), (commit, confirmation)):
            _require(records._file_metadata(base / name)[0] == root.stat().st_dev
                     and records.sealed_writer_remount(store, name, raw, root, records.study_identity(root)),
                     'Missing original PBS origin binding')
    item = disk.decode(body)
    records._fields(item, {'schema', 'proposal', 'proposal_sha256', 'quote', 'sealed_at'}, 'cutover origin')
    _require(item['schema'] == SCHEMA and disk.encode(item) == body
             and item['proposal_sha256'] == approval.digest(item['proposal'])
             and isinstance(item['quote'], str) and item['quote'].strip()
             and approval.timestamp(item['sealed_at']) <= datetime.now(timezone.utc),
             'Invalid original PBS origin record')
    return item['proposal'], body


class _Use:
    """Strictly one accounting pass. Even a returning old mount number cannot skip verification."""

    def __init__(self, root, proposal, originals, body, pending):
        self.root, self.proposal, self.originals = root, proposal, originals
        self.body, self.pending = body, pending
        verifier = originals.retirement
        self.active_since = None if verifier.offline else verifier.census_started
        # Freeze the origin read set here. A receipt for other studies can
        # include thousands of much later writers. They use normal accounting.
        base = history._base()
        self.files = {p: fp for p, fp in originals.reads.files.items()
                      if fp[-1] < originals.sealed or p.parent in (base, base / retire.REGISTRY)
                      or p == base / REGISTRY / PROOF}
        self.directories = {p: fp for p, fp in originals.reads.directories.items() if p != base / REGISTRY}

    def recheck(self):
        for path, expected in self.directories.items():
            fd = disk.directory(path)
            try:
                _require(records._fingerprint(os.fstat(fd)) == expected, 'Cutover source directory changed')
            finally:
                os.close(fd)
        for path, expected in self.files.items():
            _require(records._file_metadata(path) == expected, 'Cutover original changed during accounting')
        if self.active_since is not None:
            verifier = self.originals.retirement
            _require(verifier.consumed and not verifier.offline and verifier.census_started == self.active_since
                     and verifier.matches_origin(self.proposal['anchor'], self.proposal['anchor_sha256']),
                     'PBS original census changed during accounting')
            _fresh(self.active_since)

    def matches(self, path, record, raw, source, live, binding):
        return (binding is None and self.originals.identities[path] == live
                and self.originals.sources[path].get(source) == (sha256(raw).hexdigest(), record['study_device']))

    def verify(self):
        if self.body is not None:
            _read(self.root, pending=self.pending, expected=self.body)
        _require(history._identity(records.study_identity(self.root, apfs=True)) == self.proposal['root']
                 and all(records.study_identity(p, apfs=True) == identity
                         for p, identity in self.originals.identities.items()),
                 'PBS origin directory identity changed during accounting')
        _, anchor = retire._load(self.proposal['anchor'])
        _require(sha256(anchor).hexdigest() == self.proposal['anchor_sha256'],
                 'PBS retirement origin changed during accounting')


def activate(cfg, verifier, diagnostic, preview, *, target=None):
    """Called only by the PBS reader, before any writer enumeration or cache access."""
    entries = _entries()
    if entries is not None or preview is not None or target is not None or isinstance(verifier, retire.RoutineVerifier):
        retire.require_verifier(cfg, verifier, diagnostic, target)
    if entries is None and preview is None:
        return None
    if target is not None:
        # Scoped reads authenticate directory provenance only. All Attempts still
        # go through the account scan except the exact T265 member intersection.
        _fresh(verifier.census_started)
    elif not diagnostic:
        # T265 and this proof refer to the very same accounting pass. If
        # T265 already consumed this verifier here, do not consume it twice.
        final = records._CAPTURE_READS.get().final_retirements
        if final is None:
            _require(not verifier.consumed, 'PBS origin census was already used')
            verifier.consumed = True
        else:
            _require(final.verifier is verifier and verifier.consumed, 'Different final census verifier')
        _fresh(verifier.census_started)
    root = Path(cfg['local']['studies_root']).absolute()
    pending = False
    saved = body = None
    if preview is not None:
        _require(diagnostic, 'A PBS origin preview cannot provide action evidence')
        key, installation, cutover, body = preview
        pending = body is not None
        if not pending and entries is not None:
            raise FileExistsError('PBS cutover evidence already exists. Preserve all originals.')
    if preview is None or pending:
        saved, body = _read(root, pending=pending, expected=body)
        key = saved['anchor']
        installation = Path(saved['installation']['path'])
        cutover = Path(saved['cutover']['path'])
    proposal, originals = evidence.assemble(cfg, verifier, key, installation, cutover,
                                           saved=None if saved is None else saved['installation'])
    _require(saved is None or disk.encode(saved) == disk.encode(proposal), 'Original PBS cutover evidence changed')
    return _Use(root, proposal, originals, body, pending)


def _candidate(cfg, key, installation, cutover, body=None):
    # The same local scan, including every registration and reverse consumption.
    # No remote query and no reusable admission evidence.
    audit = records._ReservationAudit()
    verifier = retire.Verifier(cfg, offline=True)
    with records._capture_reads(diagnostic=True) as reads:
        records._read_pbs_account(cfg, reads, diagnostic=audit, retirement=verifier,
                                  cutover_preview=(key, installation, cutover, body))
        _require(reads.cutover is not None and not audit.coverage_errors
                 and not any(r['classification'] == 'refused' for r in audit.records),
                 'Incomplete PBS cutover account verification')
        for _, _, captured in audit.reads:
            captured.verify()
    if reads.final_retirements is not None:
        reads.final_retirements.verify()
    reads.cutover.recheck()
    return reads.cutover.proposal, [reads, *(r for _, _, r in audit.reads)]


def _publish(cfg, key, installation, cutover, body):
    root = Path(cfg['local']['studies_root']).absolute()
    with records._registry(REGISTRY, create=True) as store:
        _require(not os.listdir(store.fd), 'Concurrent PBS cutover publication')
        identity = records.study_identity(root)
        records._publish_study_record(store, PROOF, body, root, identity)
        records._publish_study_record(store, PENDING, _confirmation(body), root, identity)
        # A fresh capture after creating our own registry, including both pending originals.
        _, reads = _candidate(cfg, key, installation, cutover, body)
        for captured in reads:
            captured.verify()
        before = os.stat(PENDING, dir_fd=store.fd, follow_symlinks=False)
        os.link(PENDING, COMMIT, src_dir_fd=store.fd, dst_dir_fd=store.fd, follow_symlinks=False)
        os.fsync(store.fd)
        # The second name must refer to the exact validated pending inode.
        # Until the exclusive activation finishes, both names are refused.
        for name in (PENDING, COMMIT):
            current = os.stat(name, dir_fd=store.fd, follow_symlinks=False)
            _require(os.path.samestat(before, current) and current.st_nlink == 2
                     and current.st_mtime_ns == before.st_mtime_ns and current.st_size == before.st_size,
                     'Cutover confirmation changed during activation')
        reads[0].cutover.recheck()
        os.unlink(PENDING, dir_fd=store.fd)
        os.fsync(store.fd)
        _read(root, expected=body)


def review(cfg, anchor, installation, cutover, *, seal=None, quote=None):
    _require(_hex(anchor) and (seal is None) == (quote is None)
             and (seal is None or _hex(seal) and isinstance(quote, str) and quote.strip()),
             'Supply an existing retirement and pair the proposal digest with the owner decision')
    installation, cutover = Path(installation), Path(cutover)
    proposal, reads = _candidate(cfg, anchor, installation, cutover)
    digest = approval.digest(proposal)
    if seal is not None:
        _require(seal == digest, 'Reviewed PBS directory origin proposal differs')
        from ag.locks import study_operations
        roots = reads[0].cutover.originals.sources
        with study_operations(roots, independent=True), records.machine_lock(create=False):
            for captured in reads:
                captured.verify()
            _require(_entries() is None, 'Concurrent PBS origin publication')
            body = disk.encode(dict(schema=SCHEMA, proposal=proposal, proposal_sha256=digest, quote=quote,
                                    sealed_at=datetime.now(timezone.utc).isoformat()))
            try:
                _publish(cfg, anchor, installation, cutover, body)
            except (OSError, ValueError, TypeError, KeyError, OverflowError, AttributeError) as exc:
                raise ValueError('PBS origin publication unverified. Preserve all files. Do not retry.') from exc
    return dict(proposal=proposal, proposal_sha256=digest, sealed=seal is not None, action_permitted=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--anchor', required=True, help='Existing retirement key')
    parser.add_argument('--installation', required=True, help='Original execution archive')
    parser.add_argument('--cutover', required=True, help='Completed deployment evidence directory')
    parser.add_argument('--seal-sha256')
    parser.add_argument('--quote')
    args = parser.parse_args()
    try:
        from ag.pbs_cutover_origin import review as execute
        result = execute(config.load_config(), args.anchor, args.installation, args.cutover,
                         seal=args.seal_sha256, quote=args.quote)
        print(json.dumps(result, sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError, OverflowError, IndexError,
            AttributeError, subprocess.SubprocessError):
        parser.exit(1, 'Unverified PBS cutover origin. Preserve all originals. Do not retry a publication.\n')


if __name__ == '__main__':
    main()
