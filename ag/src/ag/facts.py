"""Local extraction of reported facts; scientific acceptance belongs to the reviewer."""

from hashlib import sha256
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timezone
import difflib
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import tomllib


def resolve_attempt(value, study=None, *, strict=False):
    def resolved(path):
        if strict:
            from ag.study import local_path
            return local_path(path.parent.parent, path)
        return path.resolve()

    path = Path(value).expanduser()
    if (path / 'manifest.json').is_file():
        return resolved(path)
    root = Path(study or '.').expanduser()
    if study and not root.is_dir():
        config = Path.home() / '.config' / 'ag' / 'config.toml'
        with config.open('rb') as stream:
            root = Path(tomllib.load(stream)['local']['studies_root']).expanduser() / study
    candidate = root / 'attempts' / value
    if not (candidate / 'manifest.json').is_file():
        raise ValueError(f'Attempt not found: {value}; supply its directory or --study')
    return resolved(candidate)


def gaussian_log(attempt_dir):
    """Select the input-matched log, never silently choose among unrelated logs."""
    attempt_dir = Path(attempt_dir)
    manifest = json.loads((attempt_dir / 'manifest.json').read_text())
    matched = [attempt_dir / 'outputs' / (Path(item['name']).stem + '.log')
               for item in manifest.get('inputs', [])
               if Path(item['name']).suffix.lower() in {'.gjf', '.com'}]
    matched = [p for p in matched if p.is_file()]
    logs = matched or list((attempt_dir / 'outputs').glob('*.log'))
    if len(logs) != 1:
        raise ValueError(f'{attempt_dir.name}: expected one Gaussian output log, found {len(logs)}')
    return logs[0]


def parse_counterpoise(log):
    """Strict two-fragment gas SP reader; never use the last fragment SCF as E_AB.

    Validated against T105 G16 A.03 gas-SP logs (2026-10-22): water dimer
    SHA-256 6bea540a4fb31615d2910b63aba963f03127e51d6cdd0a50176b3eee9a6d4db9;
    NH4+...H2O SHA-256 3b034d49ebab671a54bfc36e65093d2ebc6305908edb3755da5290171a5f615e.
    Their full-system/fragment basis labels and five-line summary are retained
    verbatim in test_counterpoise.py; legacy G03 marker wording is not accepted.
    """
    from ag._parse_outputs import (NUMBER, number, gaussian_job_sections,
                                   gaussian_orientation, gaussian_version, termination,
                                   HARTREE_TO_KCAL)
    from ag.gaussian_input import counterpoise_route
    from ag._profile_sources import require, normalized_method
    raw = log.read_bytes()
    text = raw.decode('utf-8', errors='replace')
    lines = text.splitlines()
    source = dict(path='outputs/' + log.name, sha256=sha256(raw).hexdigest())
    status = termination(text, 'Normal termination of Gaussian')
    if status['termination'] != 'normal':
        refusal = [i for i, line in enumerate(lines, 1)
                   if line.strip() == 'No SCRF with counterpoise/fragments.']
        return dict(**status, **gaussian_version(text), counterpoise=None,
                    counterpoise_unavailable='SCRF incompatible with counterpoise/fragments' if refusal
                    else 'CP job did not terminate normally',
                    counterpoise_error_sources=[dict(**source, line=i) for i in refusal]), None, None
    sections, warnings = gaussian_job_sections(text)
    require(len(sections) == 1 and sections[0]['termination'] == 'normal' and not warnings,
            'Counterpoise requires one normally terminated SP section; unknown output format')
    method = counterpoise_route(sections[0]['route'] or '')
    markers, full_system = [], []
    for i, line in enumerate(lines):
        if re.match(r'\s*Counterpoise:\s*doing\b', line):
            if re.fullmatch(r'\s*Counterpoise: doing full-system calculation\.\s*', line):
                full_system.append(i)
                continue
            match = re.fullmatch(
                r'\s*Counterpoise: doing calculation for fragment\s+([12]) using the basis set of '
                r'the (full-system, NewBq=T|fragment\.)\s*', line)
            require(match is not None, f'Unknown Counterpoise fragment format at line {i + 1}')
            basis = 'DCBS' if match[2] == 'full-system, NewBq=T' else 'MCBS'
            markers.append((i, basis, int(match[1])))
    require(len(markers) == 4 and {(basis, frag) for _, basis, frag in markers}
            == {(basis, frag) for basis in ('DCBS', 'MCBS') for frag in (1, 2)},
            'Expected exactly one DCBS and MCBS calculation per fragment; unknown CP format')
    require(len(full_system) == 1 and full_system[0] < markers[0][0],
            'Expected one full-system calculation before CP fragments')
    starts = [i for i, line in enumerate(lines) if re.match(r'\s*Counterpoise corrected energy\s*=', line)]
    require(len(starts) == 1 and starts[0] > markers[-1][0],
            'Expected one G16 Counterpoise summary after fragment calculations; unknown CP format')
    start = starts[0]
    specs = [('corrected_energy', r'Counterpoise corrected energy', 'Hartree', ''),
             ('bsse', r'BSSE energy', 'Hartree', ''),
             ('sum_fragments', r'sum of fragments', 'Hartree', ''),
             ('interaction_raw_printed', r'complexation energy', 'kcal/mol', r'\s+kcal/mole \(raw\)'),
             ('interaction_corrected_printed', r'complexation energy', 'kcal/mol', r'\s+kcal/mole \(corrected\)')]
    values = {}
    for offset, (key, label, unit, suffix) in enumerate(specs):
        i = start + offset
        match = re.fullmatch(r'\s*' + label + r'\s*=\s*(' + NUMBER + ')' + suffix + r'\s*',
                            lines[i] if i < len(lines) else '')
        require(match is not None, f'Unknown/truncated Counterpoise summary at line {i + 1}')
        values[key] = dict(value=number(match[1]), unit=unit, source=dict(**source, line=i + 1))

    def scf(first, last):
        matches = [(i, re.fullmatch(r'\s*SCF Done:\s+E\(([^)]+)\)\s*=\s*(' + NUMBER
                                    + r')\s+A\.U\. after\s+\d+\s+cycles\s*', lines[i]))
                   for i in range(first, last) if re.match(r'\s*SCF Done:', lines[i])]
        require(len(matches) == 1 and matches[0][1] is not None,
                f'Expected one unambiguous SCF energy between lines {first + 1} and {last}')
        i, match = matches[0]
        require(normalized_method(match[1], 1) == method['method'], 'CP SCF method differs from route')
        return dict(value=number(match[2]), unit='Hartree', source=dict(**source, line=i + 1))

    values['uncorrected_energy'] = scf(0, markers[0][0])
    fragments = {i: dict(index=i) for i in (1, 2)}
    for position, (first, basis, fragment) in enumerate(markers):
        last = markers[position + 1][0] if position + 1 < len(markers) else start
        fragments[fragment][basis.lower()] = scf(first + 1, last)
        fragments[fragment][basis.lower()]['calculation_source'] = dict(**source, line=first + 1)
    # Reject mismatched/truncated fragment groups instead of reporting plausible
    # numbers taken from different cycles. SCF print precision bounds tolerance.
    own = sum(fragment['mcbs']['value'] for fragment in fragments.values())
    ghost = sum(fragment['dcbs']['value'] for fragment in fragments.values())
    raw_energy = values['uncorrected_energy']['value']
    correction = values['bsse']['value']
    corrected = values['corrected_energy']['value']
    require(abs(corrected - raw_energy - correction) <= 1e-8
            and abs(own - values['sum_fragments']['value']) <= 1e-8
            and abs(own - ghost - correction) <= 1e-8,
            'Counterpoise summary/fragment energy sums disagree')
    require(abs((raw_energy - own) * HARTREE_TO_KCAL - values['interaction_raw_printed']['value']) <= .011
            and abs((corrected - own) * HARTREE_TO_KCAL - values['interaction_corrected_printed']['value']) <= .011,
            'Counterpoise printed interaction energies disagree with Hartree values')
    whole = '\n'.join(lines[:markers[0][0]])
    states = re.findall(r'(?m)^\s*Charge\s*=\s*(-?\d+)\s+Multiplicity\s*=\s*(\d+)(?: in supermolecule)?[ \t]*$', whole)
    require(len(states) == 1 and int(states[0][1]) == 1, 'Missing/ambiguous whole-complex charge/multiplicity')
    fragment_states = [(i, re.fullmatch(r'\s*Charge\s*=\s*(-?\d+)\s+Multiplicity\s*=\s*(\d+) in fragment\s+([12])\.\s*', line))
                       for i, line in enumerate(whole.splitlines(), 1) if ' in fragment ' in line and 'Charge' in line]
    require(len(fragment_states) == 2 and all(match is not None for _, match in fragment_states)
            and {int(match[3]) for _, match in fragment_states} == {1, 2},
            'Missing/ambiguous printed CP fragment states')
    for i, match in fragment_states:
        require(int(match[2]) == 1, 'Only singlet CP fragment output is supported')
        fragments[int(match[3])].update(charge=int(match[1]), multiplicity=int(match[2]),
                                      state_source=dict(**source, line=i))
    input_geometry = gaussian_orientation(whole, 'Input')
    geometry = gaussian_orientation(whole, 'Standard') or input_geometry
    require(geometry is not None, 'Missing whole-complex orientation before CP fragments')
    geometry_kind = 'standard' if gaussian_orientation(whole, 'Standard') else 'input'
    result = dict(termination='normal', error_hint=None, **gaussian_version(text),
                  route=sections[0]['route'], n_atoms=int(geometry.splitlines()[0]),
                  charge=int(states[0][0]), multiplicity=1, energies={'scf': raw_energy},
                  counterpoise={**values, 'fragments': list(fragments.values()), 'protocol': method},
                  job_sections=sections, fact_sources={'route': 1, 'energies.scf': 1, 'final_geometry': 1,
                                                      'final_input_geometry': 1 if input_geometry else None},
                  final_geometry_orientation=geometry_kind,
                  final_input_geometry='final_input.xyz' if input_geometry else None,
                  final_input_geometry_orientation='input' if input_geometry else None,
                  parser={'rules': 'counterpoise-two-fragment-sp-v2'}, parser_warning=None)
    return result, geometry, input_geometry


def parse_facts(attempt_dir):
    """Return facts and named geometry text in memory; never write evidence."""
    from ag._parse_outputs import (parse_gaussian, parse_xtb,
                                   gaussian_orientation, gaussian_section_text)

    attempt_dir = Path(attempt_dir)
    manifest = json.loads((attempt_dir / 'manifest.json').read_text())
    program = manifest['template']
    outputs = attempt_dir / 'outputs'
    geometries = {}
    from ag.fetch import incomplete_record
    incomplete = incomplete_record(attempt_dir)
    if incomplete:
        from ag.remote import output_names
        primary = output_names(manifest)[0]
        if primary in incomplete[1]['missing'] and program != 'crest':
            # No program log means no geometry/energy to infer. Still expose the
            # verified collection sources and scheduler error as incomplete facts.
            from ag._parse_outputs import annotate_fetch_sources
            result = dict(schema='ag-facts/1', program=program, termination='incomplete',
                          error_hint=None, n_atoms=None, charge=None, multiplicity=None,
                          route=None, opt_converged=None, final_geometry=None,
                          final_input_geometry=None, parser_warning=f'{primary} confirmed missing')
            annotate_fetch_sources(result, attempt_dir)
            return result, geometries
    if program == 'gaussian-cp':
        facts, geometry, input_geometry = parse_counterpoise(gaussian_log(attempt_dir))
        if input_geometry:
            geometries['final_input.xyz'] = input_geometry
    elif program == 'gaussian':
        log = gaussian_log(attempt_dir)
        facts, geometry = parse_gaussian(log, outputs / ('job.slurm.err' if manifest.get('scheduler') == 'slurm' else 'job.pbs.out'))
        text = log.read_text(errors='replace')
        geometry_section = facts['fact_sources']['final_geometry']
        input_geometry = gaussian_orientation(gaussian_section_text(
            text, facts['job_sections'][geometry_section - 1]), 'Input') if geometry_section else None
        facts['fact_sources']['final_input_geometry'] = geometry_section
        facts['fact_sources']['final_input_geometry_orientation'] = geometry_section
        facts['final_input_geometry'] = 'final_input.xyz' if input_geometry else None
        facts['final_input_geometry_orientation'] = 'input' if input_geometry else None
        if input_geometry:
            geometries['final_input.xyz'] = input_geometry
        if 'irc' in facts:
            from ag._irc import parse_irc
            _, endpoint = parse_irc(gaussian_section_text(
                text, facts['job_sections'][facts['fact_sources']['irc'] - 1]))
            if endpoint:
                geometries['irc_end.xyz'] = endpoint
                facts['irc']['end_geometry'] = 'irc_end.xyz'
    elif program == 'crest':
        from ag.crest_diagnostics import parse_outputs
        facts, geometry, ensemble = parse_outputs(outputs, manifest)
        if ensemble is not None:
            content = ensemble.encode('utf-8')
            geometries['mdopt.xyz'] = ensemble
            facts.update(ensemble_geometry='mdopt.xyz', ensemble_sha256=sha256(content).hexdigest())
    elif program == 'xtb':
        facts, geometry = parse_xtb(outputs, 'job.slurm.err' if manifest.get('scheduler') == 'slurm' else 'job.pbs.out')
    else:
        raise ValueError(f'Unsupported template: {program}')
    definition = manifest.get('science', {}).get('scan')
    if definition:
        from ag._scan import parse_gaussian_scan, parse_xtb_scan
        if program == 'gaussian':
            scan, scan_geometry = parse_gaussian_scan(log.read_text(errors='replace'), definition)
        elif program == 'xtb':
            scan_path = outputs / 'xtbscan.log'
            if not scan_path.is_file():
                raise ValueError('Missing xtbscan.log for declared scan')
            scan, scan_geometry = parse_xtb_scan(scan_path, (outputs / 'xtb.out').read_text(errors='replace'), definition)
        else:
            raise ValueError('Unsupported scan program')
        if scan_geometry:
            geometries['scan_points.xyz'] = scan_geometry
            content = scan_geometry.encode('utf-8')
            scan['geometries_sha256'] = sha256(content).hexdigest()
        facts['scan'] = scan
    facts = {'schema': 'ag-facts/1', 'program': program,
             'units': {'energy': 'Hartree', 'frequency': 'cm^-1', 'distance': 'angstrom',
                       'relative_energy': 'kcal/mol'},
             'n_atoms': None, 'charge': None, 'multiplicity': None, 'route': None,
             **facts, 'final_geometry': 'final.xyz' if geometry else None}
    if geometry:
        geometries['final.xyz'] = geometry
    if program != 'gaussian':
        from ag._parse_outputs import annotate_fetch_sources
        annotate_fetch_sources(facts, attempt_dir)
    return facts, geometries


def ag_provenance():
    """Identify the parser checkout, never the separately deployed Skills repo."""
    root = Path(__file__).resolve().parents[3]
    try:
        def git(*args):
            return subprocess.run(['git', '-C', str(root), *args], check=True,
                                  capture_output=True, text=True, timeout=10).stdout.strip()
        if Path(git('rev-parse', '--show-toplevel')).resolve() != root:
            raise ValueError('Not an ag checkout')
        commit = git('rev-parse', 'HEAD')
        dirty = bool(git('status', '--porcelain', '--untracked-files=normal', '--',
                         'ag/src', 'ag/pyproject.toml'))
        return dict(git_commit=commit, dirty=dirty)
    except (OSError, ValueError, subprocess.SubprocessError):
        return dict(git_commit=None, dirty=None)


def _existing_bytes(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f'{path.name} 必须是普通文件，不能是符号链接')
    return path.read_bytes() if path.exists() else None


def _difference_summary(previous, current):
    """Classify refused evidence changes without replacing the full byte diff.

    Report newly added/deleted subtrees once; recurse through shared objects so
    energy and convergence changes are visible. Arrays remain one value path.
    Use the same JSON type-sensitive comparison and root provenance exclusion
    as build_facts, rather than Python equality (where True == 1).
    """
    if not isinstance(previous, dict):
        return '差异分类：旧 facts 不是有效的 JSON 对象，无法分类；请核对完整 diff。\n'
    old = {key: value for key, value in previous.items() if key != 'ag_provenance'}
    new = {key: value for key, value in current.items() if key != 'ag_provenance'}
    canonical = lambda value: json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    try:
        canonical(old)
    except ValueError:
        return '差异分类：旧 facts 含无效 JSON 数值，无法分类；请核对完整 diff。\n'
    added, removed, changed = [], [], []

    def compare(before, after, prefix=''):
        for key in sorted(before.keys() | after.keys()):
            path = f'{prefix}.{key}' if prefix else key
            if key not in before:
                added.append(path)
            elif key not in after:
                removed.append(path)
            elif isinstance(before[key], dict) and isinstance(after[key], dict):
                compare(before[key], after[key], path)
            elif canonical(before[key]) != canonical(after[key]):
                changed.append(path)

    compare(old, new)
    conclusion = ('只有新增字段，既有值未变' if added and not removed and not changed else
                  '既有值发生变化' if changed else '存在删除字段，既有值未变')
    return ('差异分类（不含 ag_provenance）：' + conclusion + '。\n'
            + '新增的键：' + (', '.join(added) or '无') + '\n'
            + '删除的键：' + (', '.join(removed) or '无') + '\n'
            + '既有值变化的键：' + (', '.join(changed) or '无') + '\n')


class FactsConflictError(ValueError):
    """Parsed facts differ from existing evidence and require explicit refresh."""


class CrestParseIncomplete(ValueError):
    def __init__(self, facts):
        self.facts = facts
        super().__init__(facts['crest_diagnostics']['parse_error'])


def _parsed_result(facts):
    if facts.get('crest_diagnostics', {}).get('parse_status') == 'incomplete':
        raise CrestParseIncomplete(facts)
    return facts


def _publication_identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _publication_read(path, handles):
    """Read before the shared guard; pin the inode for its final metadata check."""
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None, (path, None, None)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f'{path.name} 必须是普通文件，不能是符号链接')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    handle = handles.enter_context(os.fdopen(fd, 'rb'))
    proof = (path, handle, _publication_identity(os.fstat(fd)))
    data = handle.read()
    _publication_unchanged(proof)
    return data, proof


def _publication_pin(path, handles, *, contents=False):
    """Pin local review evidence without reading large logs/checkpoints twice.

    Files retain all metadata; directories normally retain identity only.
    Directory membership matters for log selection and inventory collection.
    """
    from ag.study import local_path
    if path.is_symlink():
        raise ValueError('Symbolic links (符号链接) are not allowed in review evidence')
    path = local_path(path.parent, path)
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return path, None, None
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise ValueError('Review evidence must be a regular file or directory')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    handles.callback(os.close, fd)
    identity = _publication_identity(info)
    if stat.S_ISDIR(info.st_mode) and not contents:
        identity = identity[:3]
    proof = path, fd, identity
    _publication_unchanged(proof)
    return proof


def _publication_unchanged(proof):
    from ag.study import local_path
    path, handle, identity = proof
    local_path(path.parent, path)
    if handle is None:
        if os.path.lexists(path):
            raise ValueError(f'{path.name} 在发布前已变化，拒绝写入')
    elif (_publication_identity(os.fstat(handle if isinstance(handle, int) else handle.fileno()))[:len(identity)] != identity
          or _publication_identity(path.stat(follow_symlinks=False))[:len(identity)] != identity):
        raise ValueError(f'{path.name} 在发布前已变化，拒绝写入')


@contextmanager
def _local_review_write(root, *, run_id=None, token=None, plan_sha256=None,
                        cfg=None, action=None, attempt_ids=None):
    """Reuse the existing owner/manual guards for these local review writers."""
    from ag import autonomy, study
    root = study.local_path(Path(root).absolute(), Path(root).absolute())
    owned = any(value is not None for value in (run_id, token, plan_sha256))
    if owned and not all((run_id, token, plan_sha256)):
        raise ValueError('Local review requires run, token and plan SHA together')
    autonomous_roots = [p for p in (root, *root.parents) if os.path.lexists(p / 'autonomy')]
    if any(p != root for p in autonomous_roots):
        raise ValueError('Local review path does not belong to its autonomous study')
    try:
        study.identifier(root.name)
    except ValueError:
        if owned or autonomous_roots:
            raise ValueError('Autonomous local review requires a canonical study path') from None
        # Existing standalone directories cannot acquire an ag lease.
        yield nullcontext
        return
    if cfg is None and not owned and os.path.lexists(Path.home() / '.config/ag/config.toml'):
        from ag.config import load_config
        # Same local config as review init: all cluster names and schedulers,
        # without requiring remote credentials for an offline command.
        cfg = load_config(local_only=True)
    # A standalone directory must never lock a same-named configured study.
    if cfg is None or Path(cfg['local']['studies_root']) != root.parent:
        cfg = {'local': {'studies_root': str(root.parent)}}
        if action is None:
            attempt_ids = None  # No configured targets for a legacy review.
    if owned:
        from ag.locks import study_operation
        with study_operation(cfg, root.name):
            def publication():
                return autonomy.observation_publication_guard(cfg, root.name, run_id, token,
                    action='organize', plan_sha256=plan_sha256)
            with publication():
                pass
            yield publication
    else:
        targets = (dict(action=action, attempt_ids=attempt_ids) if action is not None
                   else dict(review_attempt_ids=attempt_ids or ()))
        with autonomy.manual_write_guard(cfg, root.name, **targets):
            yield nullcontext


def _publication_recheck(current):
    """Recheck the state yielded by the *currently held* observation guard.

    Both standalone review writers and fetch automatic facts use the same
    internal state dictionary. This is not a cached authorization or a new lock.
    """
    if current is None:  # Manual writer registration already excludes a lease.
        return
    from ag import autonomy
    try:
        versions = autonomy.versions()
        at = autonomy.number(autonomy.now())
        if at < current['updated_at']:
            raise ValueError('Autonomy clock moved backwards')
        lease = current['lease']
        plan = current['plans'][current['current_plan']]
        autonomy.eligible(current, lease['run_id'], lease['token_sha256'], versions,
                          at, 'organize', plan['sha256'])
    except (ValueError, OSError, KeyError, TypeError) as exc:
        raise autonomy.PublicationRefused(str(exc)) from exc


def _attempt_publication_sources(directory, handles):
    """The fixed facts/mode source set, including absent facts and fetch receipts."""
    proofs = [_publication_pin(p, handles) for p in
              (directory.parent.parent, directory.parent, directory,
               directory / 'manifest.json', directory / 'status.json', directory / 'facts.json')]
    for name in ('inputs', 'outputs'):
        folder = directory / name
        proofs.append(_publication_pin(folder, handles, contents=True))
        if folder.exists():
            for path in folder.iterdir():
                if path.name != '.partial':
                    proofs.append(_publication_pin(path, handles))
    receipts = sorted(directory.glob('fetch-incomplete-*.json'))
    proofs.extend(_publication_pin(p, handles) for p in receipts)
    def verify():
        if sorted(directory.glob('fetch-incomplete-*.json')) != receipts:
            raise ValueError('Fetch evidence changed before publication')
        for proof in proofs:
            _publication_unchanged(proof)
    return verify


def _publication_stage(directory, content, handles, staged, *, prefix='.facts-stage-'):
    fd, name = tempfile.mkstemp(prefix=prefix, dir=directory)
    path = Path(name)
    staged.append(path)
    handle = handles.enter_context(os.fdopen(fd, 'w+b'))
    handle.write(content)
    handle.flush()
    os.fsync(fd)
    proof = (path, handle, _publication_identity(os.fstat(fd)))
    handle.seek(0)
    if handle.read() != content:
        raise ValueError('Staged review bytes differ from the prepared content')
    _publication_unchanged(proof)
    return path, proof


def build_facts(attempt_dir, *, refresh=False, publication=None):
    """The ag facts write entry point; preserve exact old bytes before refresh."""
    directory = Path(attempt_dir).absolute()
    with ExitStack() as sources:
        verify = _attempt_publication_sources(directory, sources)
        facts, geometries = parse_facts(directory)
        if publication is not None and directory.parent.name == 'attempts':
            # CLI writers already own the operation. Direct observers may
            # lose ownership during parsing, so lock before the facts mutex
            # and recheck the owner and pinned sources at publication.
            from ag.locks import study_operations
            sources.enter_context(study_operations([directory.parent.parent]))
        return _publish_facts(directory, facts, geometries, refresh=refresh, publication=publication, verify=verify)


def _publish_facts(directory, facts, geometries, *, refresh, publication, verify):
    facts['ag_provenance'] = ag_provenance()
    content = (json.dumps(facts, indent=2, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')
    target = directory / 'facts.json'
    # Serialize two CLI writers so neither can replace an unarchived version.
    fd = os.open(directory / '.facts.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        staged, complete = [], False
        try:
            with ExitStack() as handles:
                old, target_proof = _publication_read(target, handles)
                previous = None
                same = False
                if old is not None:
                    try:
                        previous = json.loads(old)
                        if isinstance(previous, dict):
                            # A code upgrade alone must not invalidate signed evidence.
                            canonical = lambda value: json.dumps(
                                {key: item for key, item in value.items() if key != 'ag_provenance'},
                                sort_keys=True, ensure_ascii=False, allow_nan=False)
                            same = canonical(previous) == canonical(facts)
                    except (ValueError, UnicodeDecodeError):
                        pass  # Invalid old bytes still need an explicit archived refresh.
                if old is not None and not same and not refresh:
                    diff = ''.join(difflib.unified_diff(
                        old.decode('utf-8', errors='replace').splitlines(keepends=True),
                        content.decode('utf-8').splitlines(keepends=True),
                        fromfile='facts.json (existing)', tofile='facts.json (parsed)'))
                    raise FactsConflictError(_difference_summary(previous, facts)
                                     + 'facts.json 内容不同，拒绝写入；人工确认差异后使用 --refresh。\n'
                                     + f'旧 SHA-256: {sha256(old).hexdigest()}\n'
                                     f'新 SHA-256: {sha256(content).hexdigest()}\n' + diff)
                proofs, geometries_to_publish = [target_proof], []
                for name, geometry in geometries.items():
                    destination = directory / name
                    existing, proof = _publication_read(destination, handles)
                    proofs.append(proof)
                    data = geometry.encode('utf-8')
                    if existing is not None and existing != data:
                        if name in {'mdopt.xyz', 'scan_points.xyz'}:
                            raise ValueError(f'{name} differs from current parsed output; manual review required')
                        raise ValueError(f'{name} 与当前日志解析结果不一致，需人工核对')
                    if existing is None:
                        temporary, proof = _publication_stage(directory, data, handles, staged)
                        proofs.append(proof)
                        geometries_to_publish.append((temporary, destination))
                replacement = archive = archive_stage = None
                if not same:
                    replacement, proof = _publication_stage(directory, content, handles, staged)
                    proofs.append(proof)
                    if old is not None:
                        archive = directory / f'facts.{sha256(old).hexdigest()[:12]}.json'
                        archived, proof = _publication_read(archive, handles)
                        proofs.append(proof)
                        if archived is None:
                            archive_stage, proof = _publication_stage(directory, old, handles, staged)
                            proofs.append(proof)
                        elif archived != old:
                            raise ValueError(f'{archive.name} 内容不匹配，拒绝覆盖旧版')
                # All reads, comparisons, hashing and payload writes are done.
                # Only pinned-inode checks and publication hold shared locks.
                directory_fd = os.open(directory, os.O_RDONLY | os.O_NOFOLLOW)
                handles.callback(os.close, directory_fd)
                with (publication or nullcontext)() as recheck:
                    verify()
                    for proof in proofs:
                        _publication_unchanged(proof)
                    _publication_recheck(recheck)
                    for temporary, destination in geometries_to_publish:
                        os.link(temporary, destination, follow_symlinks=False)
                    if replacement is not None:
                        if old is None:
                            os.link(replacement, target, follow_symlinks=False)
                        else:
                            if archive_stage is not None:
                                os.link(archive_stage, archive, follow_symlinks=False)
                            # Manual refresh persists its backup before replacing
                            # signed facts; autonomous refresh is not permitted.
                            os.fsync(directory_fd)
                            _publication_unchanged(target_proof)
                            os.replace(replacement, target)
                os.fsync(directory_fd)
                complete = True
        finally:
            # Preserve unpublished stages after autonomous refusal/failure;
            # ordinary calls retain their historical temporary-file cleanup.
            if complete or publication is None:
                for temporary in staged:
                    temporary.unlink(missing_ok=True)
    return _parsed_result(previous if same else facts)


def _json_bytes(value):
    return (json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8')


def _facts_object(content):
    value = json.loads(content)
    if not isinstance(value, dict) or value.get('schema') != 'ag-facts/1':
        raise ValueError('Expected an ag-facts/1 JSON object')
    _json_bytes(value)  # Reject NaN/Infinity, including in the previous version.
    return value


def _field_differences(before, after, path=''):
    """JSON Pointer paths, including individual array elements and type changes."""
    if isinstance(before, dict) and isinstance(after, dict):
        changes = []
        for key in sorted(before.keys() | after.keys()):
            pointer = path + '/' + key.replace('~', '~0').replace('/', '~1')
            if key not in before:
                changes.append(dict(path=pointer, change='added', new=after[key]))
            elif key not in after:
                changes.append(dict(path=pointer, change='removed', old=before[key]))
            else:
                changes.extend(_field_differences(before[key], after[key], pointer))
        return changes
    if isinstance(before, list) and isinstance(after, list):
        changes = []
        for index in range(max(len(before), len(after))):
            pointer = f'{path}/{index}'
            if index >= len(before):
                changes.append(dict(path=pointer, change='added', new=after[index]))
            elif index >= len(after):
                changes.append(dict(path=pointer, change='removed', old=before[index]))
            else:
                changes.extend(_field_differences(before[index], after[index], pointer))
        return changes
    return ([] if _json_bytes(before) == _json_bytes(after) else
            [dict(path=path, change='changed', old=before, new=after)])


def _reparse_references(study, digest):
    """Reject links before parsing; read only text candidates, never follow links."""
    from ag.study import local_path
    references = []
    pattern = re.compile(r'(?<![0-9A-Fa-f])' + digest + r'(?![0-9A-Fa-f])')
    def failed(error):
        raise error
    for root, dirs, files in os.walk(study, followlinks=False, onerror=failed):
        for name in dirs + files:
            path = local_path(study, Path(root) / name)
            mode = path.stat().st_mode
            if not stat.S_ISDIR(mode) and not stat.S_ISREG(mode):
                raise ValueError('Study entries must be regular files or directories')
            if name in files and path.suffix.lower() in {'.md', '.json', '.csv'}:
                try:
                    content = path.read_text(encoding='utf-8')
                except UnicodeDecodeError:
                    continue  # Binary data with a text suffix is not a text reference.
                if pattern.search(content):
                    references.append(path.relative_to(study).as_posix())
    return sorted(references)


def _archive_stamp():
    return datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')


def _write_synced(handle, content):
    handle.write(content)
    handle.flush()
    os.fsync(handle.fileno())


def reparse_facts(attempt_dir, *, dry_run=False, out=None):
    with ExitStack() as sources:
        directory = Path(attempt_dir).expanduser().absolute()
        verify = _attempt_publication_sources(directory, sources)
        return _reparse_facts(directory, dry_run=dry_run, out=out, verify=verify)


def _reparse_facts(attempt_dir, *, dry_run, out, verify):
    """Locally reparse fetched evidence, preserving every prior facts version.

    All input/path/reference checks precede writes. Unlike build_facts this
    operation never exports geometries or edits study/review records.
    """
    from ag.study import local_path
    directory = Path(attempt_dir).expanduser().absolute()
    study = directory.parent.parent
    directory = local_path(study, directory)
    if directory.parent.name != 'attempts':
        raise ValueError('Reparse requires an Attempt in study/attempts')
    if dry_run != (out is not None):
        raise ValueError('--dry-run requires --out; --out is only valid with --dry-run')
    target = local_path(study, directory / 'facts.json')
    old = _existing_bytes(target)
    if old is None:
        raise ValueError('Reparse requires existing facts.json')
    previous = _facts_object(old)
    digest = sha256(old).hexdigest()
    references = _reparse_references(study, digest)
    status_path = local_path(study, directory / 'status.json')
    status_bytes = status_path.read_bytes()
    status = json.loads(status_bytes)
    if not isinstance(status, dict) or status.get('state') != 'fetched':
        raise ValueError('Reparse requires Attempt state fetched')
    # Every parser input lives under the checked Attempt tree. Gaussian uses
    # the same input-matched, unambiguous local log selection as ordinary facts.
    manifest = json.loads((directory / 'manifest.json').read_bytes())
    if manifest['template'] in ('gaussian', 'gaussian-cp'):
        gaussian_log(directory)
    else:
        primary = {'xtb': 'xtb.out', 'crest': 'crest.out'}.get(manifest['template'])
        if primary is None or not (directory / 'outputs' / primary).is_file():
            raise ValueError('Missing local program log or unsupported template')
    facts, geometries = parse_facts(directory)
    facts['ag_provenance'] = ag_provenance()
    content = _json_bytes(facts)
    _facts_object(content)
    for name, geometry in geometries.items():
        path = local_path(directory, directory / name)
        existing = _existing_bytes(path)
        if existing is not None and existing != geometry.encode('utf-8'):
            raise ValueError(f'{name} differs from parsed geometry; manual review required')
    result = dict(old_sha256=digest, new_sha256=sha256(content).hexdigest(),
                  differences=_field_differences(previous, facts),
                  references_to_old_sha256=references, dry_run=dry_run)
    if 'crest_diagnostics' in facts:
        result['crest_diagnostics'] = facts['crest_diagnostics']
    verify()
    if dry_run:
        destination = Path(out).expanduser().absolute()
        destination = local_path(destination.parent, destination)
        if destination.is_relative_to(study) or destination.suffix.lower() != '.json':
            raise ValueError('--out must be a .json file outside the study')
        if not destination.parent.is_dir() or destination.exists():
            raise ValueError('--out parent must exist and output must not exist')
        with destination.open('xb') as handle:
            try:
                _write_synced(handle, content)
            except BaseException:
                destination.unlink()  # Only this unpublished preview, never old facts.
                raise
        result['out'] = str(destination)
        return _parsed_result(result)

    history = local_path(study, directory / 'facts-history')
    if history.exists() and not history.is_dir():
        raise ValueError('facts-history must be a directory')
    archive = history / f'{_archive_stamp()}-{digest[:12]}.json'
    if archive.exists():
        raise FileExistsError('facts-history archive already exists; refusing overwrite')
    # Share the ordinary facts writer lock. Dry-run never creates this file.
    fd = os.open(directory / '.facts.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if _existing_bytes(target) != old or status_path.read_bytes() != status_bytes:
            raise ValueError('facts.json or status.json changed during reparse')
        if archive.exists():
            raise FileExistsError('facts-history archive already exists; refusing overwrite')
        fd, temporary = tempfile.mkstemp(prefix='.facts-reparse-', dir=directory)
        try:
            with os.fdopen(fd, 'wb') as handle:
                _write_synced(handle, content)
            staged = Path(temporary).read_bytes()
            _facts_object(staged)
            if staged != content:
                raise ValueError('Temporary facts validation failed')
            verify()
            history.mkdir(exist_ok=True)
            with archive.open('xb') as handle:
                try:
                    _write_synced(handle, old)
                    if sha256(archive.read_bytes()).hexdigest() != digest:
                        raise ValueError('Archived facts hash mismatch')
                except BaseException:
                    archive.unlink()  # Discard only an incomplete copy; source is untouched.
                    raise
            history_fd = os.open(history, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(history_fd)
            finally:
                os.close(history_fd)
            # Persist the new history directory entry before publishing facts;
            # otherwise a crash could retain the replacement but lose its archive.
            directory_fd = os.open(directory, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            if _existing_bytes(target) != old or status_path.read_bytes() != status_bytes:
                raise ValueError('facts.json or status.json changed during reparse')
            verify()
            os.replace(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
    result['archive'] = archive.relative_to(study).as_posix()
    return _parsed_result(result)


def write_facts(directory, *, refresh=False, reparse=False, dry_run=False, out=None,
                run_id=None, token=None, plan_sha256=None, cfg=None):
    """Standalone writer; fetch retains its own existing publication context."""
    from ag import study
    directory = Path(directory).expanduser().absolute()
    owned = any(value is not None for value in (run_id, token, plan_sha256))
    if owned and (refresh or reparse):
        raise ValueError('Autonomous facts cannot refresh or reparse existing evidence')
    if (dry_run or out is not None) and not reparse:
        raise ValueError('--dry-run and --out require --reparse')
    if reparse and dry_run:
        return reparse_facts(directory, dry_run=True, out=out)
    root = directory.parent.parent
    canonical = directory.parent.name == 'attempts'
    if canonical:
        try:
            study.identifier(directory.name)
        except ValueError:
            canonical = False
    if not canonical:
        if owned or any(os.path.lexists(p / 'autonomy') for p in (directory, *directory.parents)):
            raise ValueError('Facts in an autonomous study require a canonical Attempt path')
        context = nullcontext(nullcontext)
    else:
        context = _local_review_write(root, run_id=run_id, token=token, plan_sha256=plan_sha256,
                                      cfg=cfg, action='facts', attempt_ids=[directory.name])
    with context as publication:
        return (reparse_facts(directory, out=out) if reparse else
                build_facts(directory, refresh=refresh,
                            publication=None if publication is nullcontext else publication))


def _run(args):
    try:
        owned = any(value is not None for value in (args.run, args.token, args.plan_sha256))
        directory = resolve_attempt(args.attempt, args.study, strict=args.reparse or owned)
        facts = write_facts(directory, refresh=args.refresh, reparse=args.reparse,
                            dry_run=args.dry_run, out=args.out, run_id=args.run,
                            token=args.token, plan_sha256=args.plan_sha256)
        print(json.dumps(facts, indent=2, ensure_ascii=False, allow_nan=False))
        return 0
    except CrestParseIncomplete as exc:
        print(json.dumps(exc.facts, indent=2, ensure_ascii=False, allow_nan=False))
        print('CREST 解析未完成：' + str(exc), file=sys.stderr)
        return 1
    except ImportError as exc:
        print(f'Chemistry dependency unavailable: {exc}', file=sys.stderr)
        return 2
    except (ValueError, OSError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def register(subparsers):
    parser = subparsers.add_parser('facts', help='Extract local calculation facts')
    parser.add_argument('attempt', help='Attempt directory or attempt ID')
    parser.add_argument('--study', help='Study directory or configured study ID')
    parser.add_argument('--json', action='store_true')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--refresh', action='store_true',
                        help='After human review, archive old facts by SHA-256 and write the new version')
    modes.add_argument('--reparse', action='store_true',
                       help='Reparse fetched local logs, archive old facts and report hashes/references')
    parser.add_argument('--dry-run', action='store_true', help='Preview --reparse outside the study')
    parser.add_argument('--out', help='New .json file outside the study, required with --dry-run')
    parser.add_argument('--run', help='Current autonomous review wake')
    parser.add_argument('--token', help='Current owner lease token')
    parser.add_argument('--plan-sha256', help='Confirmed plan hash')
    parser.set_defaults(func=_run)
