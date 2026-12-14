"""Strict inline Gaussian Gen/GenECP definitions, indexed by Cartesian row.

Preserve the order of contractions and potential terms. Only spelling, grouping
of selectors and equivalent numeric notation are irrelevant to comparison.
"""
from collections import deque
from decimal import Decimal, InvalidOperation
import math
import re


_BASIS = re.compile(r'sto-3g|6-311?\+{0,2}g(?:\(d(?:,p)?\))?|def2(?:svp|tzvp|tzvpp)|lanl2dz|sdd')
_ECP = {'lanl2dz', 'sdd'}
_NUMBER = re.compile(r'[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eEdD][-+]?[0-9]+)?')


def basis_route(route):
    """Check the route independently of the center data supplied by the input."""
    # Reuse only the closed route grammar (no expansion or relaxed tail parsing).
    from ag.gaussian_relaxed import _route
    _, options = _route(route)
    method, kind = options['method'].split('/')
    if kind not in {'gen', 'genecp'} or not re.fullmatch(r'[a-z][a-z0-9+-]*', method):
        raise ValueError('General basis requires one explicit method/Gen or method/GenECP')
    if 'pseudo' in options:
        if kind != 'gen' or not re.search(r'(?<!\S)pseudo\s*=\s*read(?!\S)', route, re.I):
            raise ValueError('Only Gen Pseudo=Read is supported as a GenECP equivalent')
        kind = 'genecp'
    # The two input blocks below cannot also serve another Gaussian reader.
    allowed = {'method', 'opt', 'freq', 'sp', 'scf', 'int', 'integral', 'empiricaldispersion',
               'em', 'nosymm', 'nosymmetry', 'scrf', 'guess', 'stable', 'pseudo', '5d', '6d', '7f', '10f'}
    if (options.keys() - allowed or 'modredundant' in options.get('opt', '')
            or any('read' in value or 'rcfc' in value for key, value in options.items() if key != 'pseudo')):
        raise ValueError('General basis route has an unsupported keyword or additional reader')
    forms = [x for x in ('5d', '6d', '7f', '10f') if x in options]
    declared = re.findall(r'\b(?:5d|6d|7f|10f)\b', route.lower())
    if (sorted(declared) != sorted(forms) or any(x not in route.lower().split() for x in forms)
            or {'5d', '6d'} <= options.keys() or {'7f', '10f'} <= options.keys()):
        raise ValueError('Conflicting or invalid basis function types (5D/6D or 7F/10F)')
    return kind, ' '.join(forms).upper() or 'basis_default'


def _number(token, section, *, positive=False):
    # Do not round through binary floats or Decimal.normalize's active precision.
    if not _NUMBER.fullmatch(token):
        raise ValueError(f'{section}: invalid numeric field')
    try:
        value = Decimal(token.lower().replace('d', 'e'))
    except InvalidOperation as exc:
        raise ValueError(f'{section}: invalid exponent') from exc
    numeric = float(value)
    if not math.isfinite(numeric) or (value and not numeric) or (positive and value <= 0):
        raise ValueError(f'{section}: invalid exponent, scale or coefficient')
    if not value:
        return '0'
    fixed = format(value, 'f')
    return fixed.rstrip('0').rstrip('.') if '.' in fixed else fixed


def _take(rows, section):
    if not rows:
        raise ValueError(f'{section}: truncated block')
    return rows.popleft()


def _select(rows, symbols, assigned, section):
    fields = _take(rows, section).split()
    if len(fields) < 2 or fields[-1] != '0':
        raise ValueError(f'{section}: expected element or center selectors ending in 0')
    chosen = set()
    for token in fields[:-1]:
        if re.fullmatch(r'[1-9][0-9]*', token):
            indices = {int(token) - 1}
        elif re.fullmatch(r'[a-z]{1,2}', token):
            indices = {i for i, symbol in enumerate(symbols) if symbol == token.capitalize()}
        else:
            raise ValueError(f'{section}: invalid or optional center selector {token!r}')
        if not indices or max(indices) >= len(symbols):
            raise ValueError(f'{section}: absent element or out-of-range center {token!r}')
        if not indices.isdisjoint(chosen) or not indices.isdisjoint(assigned):
            raise ValueError(f'{section}: duplicate center assignment {token!r}')
        chosen.update(indices)
    return chosen


def _basis(rows):
    if rows and _BASIS.fullmatch(rows[0]):
        result = {'name': rows.popleft()}
    else:
        shells = []
        while rows and rows[0] != '****':
            header = rows.popleft().split()
            if (len(header) != 3 or header[0] not in {'s', 'p', 'sp', 'd', 'f', 'g'}
                    or not re.fullmatch(r'[1-9][0-9]*', header[1])):
                raise ValueError('Gen basis: unsupported name or malformed shell header')
            angular, count, scale = header
            primitives = []
            for _ in range(int(count)):
                fields = _take(rows, 'Gen basis primitive').split()
                if len(fields) != (3 if angular == 'sp' else 2):
                    raise ValueError('Gen basis: wrong number of primitive fields')
                primitives.append([_number(x, 'Gen basis', positive=i == 0) for i, x in enumerate(fields)])
            shells.append(dict(angular=angular, scale=_number(scale, 'Gen basis', positive=True),
                               primitives=primitives))
        if not shells:
            raise ValueError('Gen basis: empty definition')
        result = {'shells': shells}
    if not rows or rows.popleft() != '****':
        raise ValueError('Gen basis: each definition must end with ****')
    return result


def _ecp(rows, elements):
    from ag.gaussian_input import ATOMIC_NUMBERS
    header = _take(rows, 'ECP')
    if header in _ECP:
        if elements != {'Cu'}:
            raise ValueError('Named ECP: only Cu is supported')
        return {'name': header}
    match = re.fullmatch(r'([a-z]{1,2})-ecp\s+([0-4])\s+([1-9][0-9]*)', header)
    if not match or elements != {match[1].capitalize()}:
        raise ValueError('ECP: expected matching Element-ECP, angular momentum and core electron count')
    lmax, core = int(match[2]), int(match[3])
    if core % 2 or core >= ATOMIC_NUMBERS[match[1].capitalize()]:
        raise ValueError('ECP: invalid core electron count for selected element')
    local = 'spdfg'[lmax]
    channels = []
    for label in [local, *(f'{x}-{local}' for x in 'spdfg'[:lmax])]:
        if _take(rows, 'ECP').split() != [label, 'potential']:
            raise ValueError(f'ECP: expected {label} potential')
        count = _take(rows, 'ECP')
        if not re.fullmatch(r'[1-9][0-9]*', count):
            raise ValueError('ECP: expected positive term count')
        terms = []
        for _ in range(int(count)):
            fields = _take(rows, 'ECP term').split()
            if len(fields) != 3 or fields[0] not in {'0', '1', '2'}:
                raise ValueError('ECP: expected radial power (0, 1 or 2), exponent and coefficient')
            terms.append([int(fields[0]), _number(fields[1], 'ECP', positive=True), _number(fields[2], 'ECP')])
        channels.append(dict(angular=label, terms=terms))
    return dict(core_electrons=core, channels=channels)


def parse(route, symbols, tail):
    """Return a JSON definition in fixed atom order, never filling missing data."""
    kind, form = basis_route(route)
    if len(tail) != (2 if kind == 'genecp' else 1):
        raise ValueError(f'{kind}: expected one Gen basis section' +
                         (' and one separate ECP section' if kind == 'genecp' else ' only'))
    basis, ecp = {}, {}
    for section, block, assigned in zip(('Gen basis', 'ECP'), tail, (basis, ecp)):
        if not block.isascii():
            raise ValueError(f'{section}: expected inline ASCII data')
        rows = deque(line.strip().lower() for line in block.splitlines())
        while rows:
            indices = _select(rows, symbols, assigned, section)
            definition = _basis(rows) if section == 'Gen basis' else _ecp(rows, {symbols[i] for i in indices})
            assigned.update(dict.fromkeys(indices, definition))
    centers = []
    for i, element in enumerate(symbols):
        if i not in basis:
            raise ValueError(f'Gen basis: missing center {i + 1} ({element})')
        # Never infer all-electron use from a named ECP-family orbital basis.
        if basis[i].get('name') in _ECP and i not in ecp:
            raise ValueError(f'ECP: missing potential for {element} center {i + 1}')
        centers.append(dict(element=element, basis=basis[i], ecp=ecp.get(i)))
    return dict(kind=kind, basis_function_type=form, centers=centers)
