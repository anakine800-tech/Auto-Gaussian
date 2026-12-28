"""Read-only observations of an untrusted deployment copy. Never used by admission."""
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
import os
from pathlib import Path
import re

from ag import _autonomy_store as disk, autonomy_submission as records
from ag._pbs_legacy_directories import LegacyDirectories
from ag import pbs_history_review as history, pbs_retirement as retire, study


# Only fixed labels and counts may cross the diagnostic boundary. A comparison
# of two local byte strings never upgrades either to an authenticated source.
NEEDED = {
    'root': 'original_apfs_root_and_retirement_scope',
    'index': 'first_installation_file_root_volume_and_generation_binding',
    'events': 'complete_original_creation_events_and_sequence_bounds',
    'archive': 'independently_sealed_pre_fault_inventory_and_cutover_deltas',
    'registry': 'all_original_writer_pairs_and_sibling_membership',
    'autonomy': 'original_ownership_events_plan_consumption_and_publication',
    'attempt': 'frozen_inputs_authorization_journal_and_terminal_receipts',
    'batch': 'original_ordered_writer_window_and_each_error_record',
    'slurm': 'complete_site_history_with_duplicates_dbindex_owner_times_workdir_exit_and_resources',
    'account': 'unique_login_server_job_bindings_and_fresh_full_censuses',
    'integrity': 'unchanged_descriptor_bound_originals',
}
INVALID = (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError, RecursionError)
INDEX = 'pbs-legacy-event-index.json'


class Report:
    def __init__(self):
        self.counts = Counter()
        self.issues = Counter()
        self.attempts = []

    def add(self, stage, code, status='unverified', count=1):
        if count:
            self.issues[stage, code, status] += count

    @contextmanager
    def check(self, stage, code, status='unverified'):
        try:
            yield
        except INVALID:
            self.add(stage, code, status)

    def result(self):
        # This inspector has no verifier for a pre-fault, externally protected
        # inventory. In particular, nothing in the archive can clear these gaps.
        self.add('archive', 'archive_provenance_unverified')
        self.add('registry', 'historical_membership_unverified')
        self.add('events', 'original_event_coverage_unverified')
        self.add('account', 'live_census_not_performed')
        return dict(schema='ag-pbs-archive-inspection/1', read_only=True, ok=False,
                    scheduler_queried=False, action_permitted=False, recovery_complete=False,
                    reserved_cores=None, committed_cores=None, queued_cores=None, available_cores=None,
                    counts=dict(self.counts), attempts=self.attempts,
                    findings=[dict(stage=stage, code=code, status=status, count=count,
                                   needed=NEEDED[stage])
                              for (stage, code, status), count in sorted(self.issues.items())])


def require(condition):
    if not condition:
        raise ValueError('Inconsistent local evidence')


def names(path, reads, dev=None, *, optional=False):
    try:
        result = history._entries(path, reads)
    except FileNotFoundError:
        if not optional:
            raise
        records._remember_absence(path)
        return []
    require(dev is None or reads.directories[path][0] == dev)
    return result


def read(path, reads, dev=None):
    """One regular, single-link file, no redirects, checked again at end of scan."""
    parent = disk.directory(path.parent)
    try:
        reads.directory(path.parent, parent)
        with os.fdopen(disk.Store(parent).open(path.name, os.O_RDONLY), 'rb') as stream:
            fp = records._fingerprint(os.fstat(stream.fileno()))
            require(dev is None or fp[0] == dev)
            raw = stream.read()
            reads.remember(path, fp, records._fingerprint(os.fstat(stream.fileno())), raw)
            return raw
    finally:
        os.close(parent)


@dataclass
class Registry:
    # Keys are lexical paths RELATIVE to the fixed machine registry. Never
    # open study_path, config_path or a filename supplied by archived JSON.
    groups: dict = field(default_factory=lambda: defaultdict(dict))
    budgets: dict = field(default_factory=dict)
    digests: dict = field(default_factory=dict)
    index: bytes | None = None
    lookup: dict | None = None


def inventory(base, reads, report, dev, *, backup=False):
    data = Registry()
    label = 'backup' if backup else 'current'
    stage = 'archive' if backup else 'registry'
    prefix = 'ledger-' if backup else ''
    entries = names(base, reads, dev)

    def original(path):
        raw = read(path, reads, dev)
        if backup:
            data.digests[str(path.relative_to(base))] = sha256(raw).hexdigest()
        return raw

    if prefix + INDEX not in entries:
        report.add('archive' if backup else 'index', 'backup_index_missing' if backup else 'index_missing', 'missing')
    else:
        with report.check(stage if backup else 'index', label + '_index_unreadable'):
            data.index = original(base / (prefix + INDEX))
    # Parse inventory independently of any ability to open the native service.
    if data.index is not None:
        with report.check('archive' if backup else 'index',
                          'backup_index_invalid' if backup else 'index_invalid', 'conflict'):
            lookup = LegacyDirectories._parse_index(data.index)
            require(lookup and all(retire._hex(k) for k in lookup)
                    and disk.encode(dict(schema='ag-pbs-directory-event-index/1', events=lookup)) == data.index)
            data.lookup = lookup
            tag = 'backup_' if backup else ''
            report.counts[tag + 'indexed_objects'] = len(lookup)
            report.counts[tag + 'indexed_events'] = sum(map(len, lookup.values()))
    for kind in ('manual-writers', 'autonomy-studies', 'autonomy-reservations'):
        folder = base / (prefix + kind)
        with report.check(stage, label + '_registry_unreadable'):
            for member in names(folder, reads, dev, optional=True):
                with report.check(stage, label + '_registration_invalid', 'conflict'):
                    if kind == 'manual-writers':
                        require(retire._hex(member))
                        data.groups[member]  # retain empty buckets
                        files = names(folder / member, reads, dev)
                        require(files)
                        for name in files:
                            with report.check(stage, label + '_writer_invalid', 'conflict'):
                                require(re.fullmatch(r'[0-9a-f]{32}\.(?:claim|complete)\.json', name))
                                path = folder / member / name
                                raw = original(path)
                                value = disk.decode(raw)
                                require(value['writer_id'] == name[:32] and disk.encode(value) == raw)
                                if name.endswith('.claim.json'):
                                    require(value['study_key'] == member
                                            and history._key(value['study_path']) == member)
                                data.groups[member][Path(kind, member, name)] = raw
                                report.counts[label + '_writer_files'] += 1
                    else:
                        raw = original(folder / member)
                        row = disk.decode(raw)
                        key = row['study_key']
                        require(retire._hex(key) and disk.encode(row) == raw)
                        if kind == 'autonomy-studies':
                            require(member == key + '.json' and history._key(row['study_path']) == key
                                    and row['schema'] == 'ag-autonomy-study-location/1')
                        else:
                            location = records._record_location(row)
                            require(row['schema'] == records.RESERVATION_SCHEMA
                                    and location.is_absolute() and '..' not in location.parts
                                    and study.identifier(row['study_id']) and study.identifier(row['attempt_id'])
                                    and history._key(location.parent.parent) == key
                                    and member == records._filename(location))
                        data.groups[key][Path(kind, member)] = raw
                        report.counts[label + '_' + kind.replace('-', '_')] += 1
    report.counts[label + '_groups'] = len(data.groups)
    if backup:
        for name in entries:
            if name.startswith('ledger-budget-') and name.endswith('.json'):
                with report.check('archive', 'backup_budget_invalid', 'conflict'):
                    value = disk.decode(original(base / name))
                    require(name == 'ledger-budget-' + value['cluster'] + '.json'
                            and isinstance(value['attempts'], dict))
                    data.budgets[value['cluster']] = value['attempts']
    return data


def _references(doc, data, report):
    """Compare explicitly named backup files without opening a manifest path."""
    entries = doc.get('items', doc)
    if not isinstance(entries, dict):
        report.add('archive', 'manifest_layout_unverified')
        return
    compared = set()
    for field, digest in entries.items():
        name = field.removeprefix('backup/')
        if not name.startswith('ledger-') or not retire._hex(digest):
            continue
        if name not in data.digests:
            report.add('archive', 'manifest_member_unverified')
        elif data.digests[name] != digest or name in compared:
            report.add('archive', 'manifest_digest_conflict', 'conflict')
        else:
            report.counts['matching_manifest_references'] += 1
        compared.add(name)
    if not compared:
        report.add('archive', 'manifest_layout_unverified')
    elif data.digests.keys() - compared:
        report.add('archive', 'partial_manifest_coverage')


def deployment(path, reads, report, dev, sealed):
    """Look only at the documented deployment layout, including all cutovers."""
    data = Registry()
    with report.check('archive', 'backup_unreadable'):
        data = inventory(path / 'backup', reads, report, dev, backup=True)
    manifests = [path / 'before.json']
    with report.check('archive', 'cutover_unreadable'):
        for name in names(path, reads, dev):
            if not re.fullmatch(r'cutover-[0-9]+', name):
                continue
            report.counts['cutovers'] += 1
            folder = path / name
            with report.check('archive', 'cutover_invalid', 'conflict'):
                files = names(folder, reads, dev)
                manifests.extend(folder / leaf for leaf in ('before.json', 'preserved.json', 'completed.json'))
                for leaf in files:
                    if leaf.endswith('-audit.json'):
                        with report.check('archive', 'audit_invalid', 'conflict'):
                            audit = disk.decode(read(folder / leaf, reads, dev))
                            require(isinstance(audit, dict) and audit)
                            report.counts['audit_documents'] += 1
                            if audit.get('ok') is not True:
                                report.add('archive', 'audit_result_unverified')
    for manifest in manifests:
        with report.check('archive', 'manifest_unverified'):
            raw = read(manifest, reads, dev)
            doc = disk.decode(raw)
            require(isinstance(doc, dict) and doc)
            report.counts['deployment_documents'] += 1
            _references(doc, data, report)
            # A text occurrence is useful for triage only. The historical
            # digest algorithm and coverage of the enclosing list are unknown.
            if data.index and (b'"' + sha256(data.index).hexdigest().encode() + b'"') in raw:
                report.counts['documents_mentioning_index_digest'] += 1
    # Late copies remain readable for diagnosis but their timestamps cannot
    # extend the retirement boundary, including for a byte-identical copy.
    if sealed is None:
        report.add('archive', 'copy_chronology_unverified')
    else:
        late = sum(fp[-1] >= sealed for item, fp in reads.files.items() if path in item.parents)
        report.add('archive', 'copy_at_or_after_retirement', 'conflict', late)
    if not report.counts['cutovers']:
        report.add('archive', 'cutover_missing', 'missing')
    if not report.counts['audit_documents']:
        report.add('archive', 'audit_missing', 'missing')
    if not report.counts['documents_mentioning_index_digest']:
        report.add('archive', 'index_digest_reference_missing', 'missing')
    return data


def compare(current, backup, siblings, report):
    indexed = current.lookup
    if current.index is not None and backup.index is not None and current.index != backup.index:
        report.add('archive', 'index_bytes_differ', 'conflict')
    for key in sorted(current.groups.keys() | backup.groups.keys() | siblings.keys()):
        left, right = current.groups.get(key, {}), backup.groups.get(key, {})
        if indexed is None:
            report.counts['records_with_unknown_membership'] += len(left.keys() - right.keys())
            report.add('index', 'index_membership_unverified')
        elif key in indexed:
            if key not in siblings:
                report.add('registry', 'indexed_study_missing', 'missing')
            if not left:
                report.add('registry', 'indexed_registry_missing', 'missing')
            if not right:
                report.add('archive', 'indexed_backup_group_missing', 'missing')
            report.add('archive', 'indexed_backup_member_missing', 'missing', len(left.keys() - right.keys()))
        elif left.keys() - right.keys():
            # Independent writers can legitimately appear after a backup.
            report.counts['additional_unindexed_records'] += len(left.keys() - right.keys())
        report.add('registry', 'archive_member_not_in_current', 'conflict', len(right.keys() - left.keys()))
        for name in left.keys() & right.keys():
            if left[name] != right[name]:
                report.add('archive', 'registration_bytes_differ', 'conflict')
            else:
                report.counts['matching_registration_bytes'] += 1
        if key in siblings and not left:
            report.add('registry', 'unregistered_sibling', 'missing')
        if key not in siblings and (indexed is None or key not in indexed):
            report.counts['groups_outside_configured_tree'] += 1
            report.add('registry', 'other_root_or_missing_study')
