"""Invented Cu/H numbers exercise provenance and arithmetic, never method choice."""
import json
import math
from pathlib import Path

import pytest
from goodvibes.thermo import calc_electronic_entropy, J_TO_AU

from ag import attempt, study
from ag._profile_sources import DEFAULT_SETTINGS, load_species, protocol
from ag.backlog import _timing_fields
from ag.facts import build_facts
from ag.profile import calculate_profile, markdown, write_profile, R_KCAL
from ag.thermo import calculate_thermo, HARTREE_TO_KCAL, R_HARTREE, write_analysis
from test_core import cfg
from test_gaussian_input import _POTENTIAL
from test_route_wrap import section, TABLE, FREQUENCIES
from test_thermo_sections import GEOMETRY, THERMAL


@pytest.fixture
def copper(cfg):
    study.init(cfg, 'cu')
    return Path(cfg['local']['studies_root']) / 'cu'


TAIL = 'Cu 0\nLANL2DZ\n****\nH 0\nDef2SVP\n****\n\nCu 0\nLANL2DZ'
TEMP = DEFAULT_SETTINGS['temperature_K']


def model(cfg, copper, label, mult, *, kcal=0, basis='GenECP', tail=TAIL, method=None,
          form='5D 7F', charge=None, sp=False, ts=False, compensate=False, split=False):
    """Synthetic rigid three-center gas output. Only the supplied levels vary."""
    if charge is None:
        charge = mult % 2
    method = method or ('RHF' if mult == 1 else 'UHF')
    base = f'#p {method}/{basis} {form}'
    job = 'SP' if sp else 'Opt Freq' if split else 'Freq'
    route = f'{base} {job}'
    source = copper / 'structures' / 'cu.gjf'
    source.write_text(f'{route}\n\nSynthetic\n\n{charge} {mult}\n'
                      f'Cu 0.0 0.0 0.0\nH 0.0 0.8 0.6\nH 0.0 -0.8 0.6\n\n{tail}\n\n')
    manifest = attempt.prepare(cfg, study_name='cu', template='gaussian', input_path=source,
                               tier='simple', walltime='00:05:00', label=label, method_basis='Synthetic')
    directory = attempt.find(cfg, manifest['attempt_id'])
    attempt.verified_files(cfg, directory, manifest)
    geometry = (GEOMETRY.replace('1          8', '1         29')
                .replace('Charge = 0 Multiplicity = 1', f'Charge = {charge} Multiplicity = {mult}'))
    if compensate:
        kcal += R_KCAL * TEMP * math.log(mult)
    electronic = -75.0 + kcal / HARTREE_TO_KCAL
    scf = f' SCF Done:  E({method}) =  {electronic:.13f} A.U. after 1 cycles\n'
    if mult > 1:
        ss = (mult ** 2 - 1) / 4
        scf += f' S**2 before annihilation     {ss + 0.02:.5f},   after     {ss:.5f}\n'
    text = ''
    common = (' Gaussian 16, Revision A.03,\n' + geometry
              + f" General basis read from cards: ({form.replace(' ', ', ')})\n" + scf)
    if split:
        text = section(' ' + base + ' Opt Freq', body=common + ' Step number 1\n'
                       + TABLE + ' Optimization completed.\n')
        route = base + ' Freq'
    body = common
    if not sp:
        body += (FREQUENCIES.replace('1000.0', '-1000.0') if ts else FREQUENCIES)
        body += TABLE + THERMAL.replace('18.01056', '65.00000')
    text += section(' ' + route, body=body, step=2 if split else None)
    (directory / 'outputs/cu.log').write_text(text)
    build_facts(directory)
    return directory


def spec(directory, cached=False, sp=None):
    row = {'attempt_id': directory.name}
    if sp:
        row['spc_attempt_id'] = sp.name
    if cached:
        table = calculate_thermo([directory], spc={str(directory): str(sp)} if sp else None)
        path = directory.parent.parent / 'analyses' / (directory.name + '.json')
        path.write_text(json.dumps(table))
        return {'thermo': path.name, 'single_conformer_reason': 'Synthetic arithmetic'}
    return {'attempts': [row], 'single_conformer_reason': 'Synthetic arithmetic'}


def face(name, mult):
    return {'id': 'face-' + name, 'multiplicity': mult, 'reference': name,
            'states': [{'id': name, 'kind': 'minimum', 'species': {name: 1}}]}


def comparison(copper, a, b, *, cached=False, mult=(1, 3), reference=None):
    path = copper / 'analyses' / 'compare.json'
    data = {'species': {'A': spec(a, cached), 'B': spec(b, cached)},
            'surfaces': [face('A', mult[0]), face('B', mult[1])],
            'reference': 'A', 'spin_comparisons': [
                {'a': 'A', 'b': 'B', 'reason': 'Synthetic R/U/RO comparison at identical base method'}]}
    if reference:
        data['species']['zero'] = spec(reference, cached)
        data['surfaces'].append(face('zero', 1))
        data['reference'] = 'zero'
    path.write_text(json.dumps(data))
    return path, data


@pytest.mark.parametrize('basis', ['Gen', 'GenECP', 'Gen Pseudo=Read'])
def test_route_alone_never_authorizes_protocol_or_timing(tmp_path, basis):
    route = f'#p UHF/{basis} Freq'
    with pytest.raises(ValueError, match='Custom basis'):
        protocol(route, 3)
    assert _timing_fields(tmp_path, {'template': 'gaussian', 'science': {
        'multiplicity': 3, 'route': route, 'n_atoms': 3}}) == ('gaussian:freq', None, 3)


@pytest.mark.parametrize('cached', [False, True])
def test_cross_surface_signed_differences_do_not_subtract_local_zeros(cfg, copper, cached):
    zero = model(cfg, copper, 'zero', 1)
    a = model(cfg, copper, 'a', 3, kcal=2, compensate=True, split=True)
    b = model(cfg, copper, 'b', 5, kcal=5, compensate=True, basis='Gen Pseudo=Read',
              tail=TAIL.replace('Cu 0', '1 0').replace('H 0', '2 3 0').lower())
    path, data = comparison(copper, a, b, cached=cached, mult=(3, 5), reference=zero)
    data['spin_comparisons'].append({'a': 'B', 'b': 'A', 'reason': 'reverse order'})
    path.write_text(json.dumps(data))
    result = calculate_profile(path)
    assert [s['states'][0]['relative_G_kcal'] for s in result['surfaces']] == [0, 0, 0]
    assert [s['states'][0]['common_G_kcal'] for s in result['surfaces']] == pytest.approx([2, 5, 0])
    pairs = result['spin_comparisons']
    assert [p['delta_G_kcal'] for p in pairs] == pytest.approx([3, -3])
    assert pairs[0]['sources']['b']['B']['attempts'] == [b.name]
    assert pairs[0]['sources']['a']['A']['methods']['frequency'] == 'uhf'
    assert pairs[0]['reference'] == 'zero'
    assert all(s['steps'] == [] for s in result['surfaces'])
    assert not any(k in json.dumps(pairs) for k in ('kinetics', 'barrier', 'selectivity', 'energetic_span'))
    src = result['species']['A']['conformers'][0]['frequency_source']
    assert [s['section_index'] for s in src['spin_sections']] == [2, 1]
    assert src['frozen_basis']['input_sha256'] != result['species']['B']['conformers'][0][
        'frequency_source']['frozen_basis']['input_sha256']
    js, md = write_profile(result, path)
    assert json.loads(js.read_text()) == result
    assert 'ΔG(B−A) = +3.000000 kcal/mol' in md.read_text()
    assert 'ΔG(A−B) = -3.000000 kcal/mol' in md.read_text()
    assert 's2_after_annihilation=2.0' in md.read_text()
    with pytest.raises(FileExistsError):
        write_profile(result, path)
    del data['reference']
    path.write_text(json.dumps(data))
    separate = calculate_profile(path)
    assert separate['spin_comparisons'] == [] and '共同参考态' in markdown(separate)
    assert all('common_G_kcal' not in s['states'][0] for s in separate['surfaces'])


@pytest.mark.parametrize('mult', [2, 3])
def test_goodvibes_electronic_entropy_counted_exactly_once(cfg, copper, mult):
    # Synthetic masses, rotations, vibrations and SCF energies are identical.
    singlet = model(cfg, copper, 'closed', 1)
    a, twin = [model(cfg, copper, label, mult) for label in ('spin', 'twin')]
    entropy = R_HARTREE * math.log(mult)
    assert calc_electronic_entropy(mult) / J_TO_AU == pytest.approx(entropy)
    base = calculate_thermo([singlet])['rows'][0]
    table = calculate_thermo([a, twin])
    for row in table['rows']:
        assert row['qh_S'] - base['qh_S'] == pytest.approx(entropy, abs=1e-12)
        assert row['qh_G'] - base['qh_G'] == pytest.approx(-TEMP * entropy, abs=1e-10)
        assert row['degeneracy'] == 1 and row['population'] == pytest.approx(0.5)
    assert table['ensemble_G'] - base['qh_G'] == pytest.approx(
        -TEMP * (entropy + R_HARTREE * math.log(2)), abs=1e-10)
    assert 's2_line=' in write_analysis(table, copper)[1].read_text()
    b = model(cfg, copper, 'higher', mult + 2)
    path, _ = comparison(copper, a, b, mult=(mult, mult + 2))
    pair, = calculate_profile(path)['spin_comparisons']
    assert 'paths' not in pair
    assert pair['delta_G_kcal'] == pytest.approx(-R_KCAL * TEMP * math.log((mult + 2) / mult))


@pytest.mark.parametrize('cached', [False, True])
@pytest.mark.parametrize('problem,error', [
    ('charge', 'total charge'), ('ecp', 'basis/ECP'), ('form', 'protocol'),
    ('method', 'protocol'), ('spin', 'multiplicity differs'), ('settings', 'standard_state'),
    ('no-reason', 'reason'), ('selectivity', 'selectivity'), ('coupling', 'coupling review'),
])
def test_incompatible_surfaces_never_emit_a_gap(cfg, copper, cached, problem, error):
    a = model(cfg, copper, 'a', 1)
    kwargs = {'charge': {'charge': -1}, 'ecp': {'tail': TAIL.replace('\n\nCu 0\nLANL2DZ', '\n\nCu 0\nSDD')},
              'form': {'form': '6D 10F'}, 'method': {'method': 'UB3LYP'}}.get(problem, {})
    b = model(cfg, copper, 'b', 3, **kwargs)
    path, data = comparison(copper, a, b, cached=cached)
    if problem == 'spin':
        data['surfaces'][1]['multiplicity'] = 1
    if problem == 'no-reason':
        data['spin_comparisons'][0]['reason'] = ' '
    if problem == 'selectivity':
        data['selectivity'] = []
    if problem == 'coupling':
        data['surfaces'][1]['states'][0]['species']['B'] = 2
    if problem == 'settings':
        data['standard_state'] = 'unknown'
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match=error):
        calculate_profile(path)
    assert not path.with_name('compare-profile.json').exists()


@pytest.mark.parametrize('cached', [False, True])
@pytest.mark.parametrize('problem,error', [
    ('bytes', 'SHA-256'), ('manifest', 'summary'), ('relaxed', 'strict Gaussian'),
    ('centers', 'center order'), ('scf', 'SCF method'), ('route', 'basis_function_type'),
    ('printed', 'basis_function_type'), ('standard', 'standard basis'),
])
def test_frozen_mixed_basis_requires_same_actual_section(cfg, copper, cached, problem, error):
    directory = model(cfg, copper, 'c', 3)
    row = spec(directory, cached)
    log, inp = directory / 'outputs/cu.log', directory / 'inputs/cu.gjf'
    manifest = directory / 'manifest.json'
    if problem == 'bytes':
        inp.write_bytes(inp.read_bytes() + b'\n')
    elif problem in ('manifest', 'relaxed'):
        data = json.loads(manifest.read_text())
        if problem == 'manifest':
            data['science']['general_basis']['centers'][0]['ecp']['name'] = 'sdd'
        else:
            data['input_validation'] = {'mode': 'relaxed', 'method_verified': False}
        manifest.write_text(json.dumps(data))
    else:
        before, after = {'centers': ('1         29', '1          8'), 'scf': ('E(UHF)', 'E(ROHF)'),
                         'route': ('5D 7F', '6D 10F'), 'printed': ('5D, 7F', '6D, 10F'),
                         'standard': ('General basis read from cards:', 'Standard basis: STO-3G')}[problem]
        assert before in log.read_text()
        log.write_text(log.read_text().replace(before, after))
        if problem == 'route' and cached:
            error = 'job sections differ'
    with pytest.raises(ValueError, match=error):
        load_species('cu', row, copper, copper / 'analyses', DEFAULT_SETTINGS)


def test_explicit_ecp_parameter_and_shared_centers(cfg, copper):
    tail = TAIL.rsplit('\n', 1)[0] + '\n' + _POTENTIAL
    a = model(cfg, copper, 'a', 3, tail=tail)
    b = model(cfg, copper, 'b', 3, tail=tail.replace('3.5', '35D-1'))
    c = model(cfg, copper, 'c', 3, tail=tail.replace('3.5', '3.51'))
    assert calculate_thermo([a, b])['rows'][0]['population'] == pytest.approx(0.5)
    with pytest.raises(ValueError, match='frequency_protocol'):
        calculate_thermo([a, c])
    first = 'Cu 0\nDef2SVP\n****\n2 0\nSTO-3G\n****\n3 0\nDef2TZVP\n****'
    other = first.replace('2 0', '4 0').replace('3 0', '2 0').replace('4 0', '3 0')
    x = model(cfg, copper, 'x', 3, basis='Gen', tail=first)
    y = model(cfg, copper, 'y', 3, basis='Gen', tail=other)
    with pytest.raises(ValueError, match='frequency_protocol'):
        calculate_thermo([x, y])


def test_spc_layers_reproduce_cache_and_detect_forgery(cfg, copper):
    a = model(cfg, copper, 'a', 3)
    sp = model(cfg, copper, 'sp', 3, method='ROHF', kcal=1, sp=True)
    defs = [spec(a, cached, sp) for cached in (False, True)]
    direct, cached = [load_species('X', s, copper, copper / 'analyses', DEFAULT_SETTINGS) for s in defs]
    assert direct == cached
    c, = direct['conformers']
    assert c['pairing_evidence']['rmsd_angstrom'] < 1e-9
    assert c['frequency_source']['protocol']['method'] == 'uhf'
    assert c['electronic_energy_source']['protocol']['method'] == 'rohf'
    assert c['electronic_energy_source']['spin_sections'][0]['multiplicity'] == 3
    path = copper / 'analyses' / defs[1]['thermo']
    original = path.read_text()
    for key in ('energy', 'pairing', 'source'):
        data = json.loads(original)
        row, = data['rows']
        if key == 'energy':
            row['qh_G'] += 0.1
            row['qh_H'] += 0.1
            data['ensemble_G'] += 0.1
        elif key == 'pairing':
            row['pairing_evidence']['rmsd_angstrom'] = 1
        else:
            row['frequency_source']['frozen_basis']['input_sha256'] = '0' * 64
        path.write_text(json.dumps(data))
        with pytest.raises(ValueError, match='cached'):
            load_species('X', defs[1], copper, copper / 'analyses', DEFAULT_SETTINGS)


def test_same_surface_ts_review_and_mixed_conformers(cfg, copper):
    a, b = model(cfg, copper, 'a', 1), model(cfg, copper, 'b', 3, method='ROHF')
    ts = model(cfg, copper, 'ts', 1, ts=True, kcal=8)
    path, data = comparison(copper, a, b)
    data['species']['ts'] = spec(ts)
    data['surfaces'][0]['states'] += [
        {'id': 'top', 'kind': 'ts', 'species': {'ts': 1}},
        {'id': 'end', 'kind': 'minimum', 'species': {'A': 1}}]
    path.write_text(json.dumps(data))
    (ts / 'review.md').write_text('profile_review: pass\n')
    with pytest.raises(ValueError, match='TS review'):
        calculate_profile(path)
    (ts / 'review.md').write_text('profile_review: pass\nimaginary_mode_matches: true\n')
    result = calculate_profile(path)
    assert len(result['surfaces'][0]['steps']) == 1 and result['surfaces'][1]['steps'] == []
    data['surfaces'][0]['states'][-1]['species'] = {'B': 1}
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match='cross-spin'):
        calculate_profile(path)
    with pytest.raises(ValueError, match='mixed conformer identities'):
        load_species('X', {'attempts': [{'attempt_id': d.name} for d in (a, b)]},
                     copper, copper / 'analyses', DEFAULT_SETTINGS)
