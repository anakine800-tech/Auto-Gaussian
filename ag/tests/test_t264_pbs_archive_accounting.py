"""T264 never participates in account admission, including after inspection."""
from copy import deepcopy
from pathlib import Path

import pytest

from ag import _pbs_legacy_directories as legacy, _pbs_legacy_events as events
from ag import autonomy_submission as records, config, node_targeting as nodes
from ag import pbs_archive_review as inspect, pbs_history_review as history
from ag import state, submit
from ag.transport import Result
from test_autonomy_submission import actual_unknown_resolution, selector  # noqa: F401
from test_core import Fake, allow, cfg, prepared  # noqa: F401
from test_pbs_retirement import historical  # noqa: F401
from test_t216_reservation_audit import snapshot
from test_t263_pbs_history_review import expired, seal, separate_synthetic_writes  # noqa: F401


def _balance(cfg, manifest, visible, *, running=True):
    # Use the production queue join, including original retirement censuses,
    # reverse checks and deduplication. Only the scheduler rows are synthetic.
    selected = config.select_cluster(deepcopy(cfg))
    selected['node_targeting'] = {'occupied_policy': {'server': 'fixture'}}
    external = {'job_id': '777.fixture', 'Job_Owner': 'fixture@fixture', 'Job_Name': 'elsewhere',
                'job_state': 'R', 'Resource_List.nodes': '1:ppn=16', 'exec_host': 'node/0-15'}
    rows = [external] if running else []
    if visible:
        rows.append({'job_id': '456.fixture', 'Job_Owner': 'fixture@fixture',
                     'Job_Name': manifest['pbs_job_name'], 'job_state': 'Q', 'Resource_List.nodes': '1:ppn=8'})
    response = Result(stdout='\n'.join(['AG_OWNER fixture', *[r['job_id'] for r in rows], 'AG_END', '']))
    return nodes.observe_occupied_account(selected, [dict(own_slots_consistent=True)], rows, 'fixture', None,
                                          response=response, shared_account=True)


def test_unseen_and_visible_are_counted_once_with_closed_history(
        cfg, expired, tmp_path, monkeypatch, request):
    _, key, _, original, _ = expired
    # Existing T263 path, not a new archival credential.
    seal(cfg, key)
    folder, manifest = request.getfixturevalue('prepared')
    allow(monkeypatch)
    transport = Fake(cfg)
    transport.qsub = Result(stdout='456.fixture\n')
    submit.submit(cfg, [folder.name], transport)
    receipt = next((history._base() / history.REGISTRY).glob('*.json'))
    before = (original.read_bytes(), receipt.read_bytes())
    expected = {'occupied_queue_account': dict(server='fixture', committed=24, queued=8)}
    for visible in (False, True):
        assert _balance(cfg, manifest, visible, running=False)['occupied_queue_account'] == dict(
            server='fixture', committed=8, queued=8)
        assert _balance(cfg, manifest, visible) == expected
    result = inspect.inspect(cfg, key, tmp_path / 'no-archive')
    assert result['reserved_cores'] is None and not result['action_permitted']
    assert (original.read_bytes(), receipt.read_bytes()) == before
    assert result['counts']['unindexed_studies'] == 1

    def forbidden(*args, **kwargs):
        pytest.fail('Ordinary accounting must never invoke archival inspection')

    monkeypatch.setattr(inspect, 'deployment', forbidden)
    monkeypatch.setattr(inspect, 'inspect', forbidden)
    for visible in (False, True):
        assert _balance(cfg, manifest, visible, running=False)['occupied_queue_account'] == dict(
            server='fixture', committed=8, queued=8)
        assert _balance(cfg, manifest, visible) == expected
    monkeypatch.setattr(events, 'event_store_uuid', lambda dev: 'f' * 32)
    withdrawn = _balance(cfg, manifest, True)
    assert 'occupied_queue_error' in withdrawn and 'occupied_queue_account' not in withdrawn


@pytest.mark.parametrize('expired', ['legacy'], indirect=True)
def test_inspection_cannot_unblock_a_damaged_account(cfg, expired, tmp_path, monkeypatch):
    _, key, _, _, _ = expired
    monkeypatch.setattr(legacy._DarwinEvents, 'get_id', lambda *args: 3)
    before = snapshot(history._base())
    for phase in ('before', 'after'):
        if phase == 'after':
            result = inspect.inspect(cfg, key, tmp_path / 'absent')
            assert not result['ok'] and result['committed_cores'] is None
        with pytest.raises(ValueError):
            history.review(cfg, key)
        audit = records.audit_reservations(cfg, pbs_cluster='default')
        assert not audit['ok'] and audit['pbs']['local_placements'] is None
        assert not audit['action_permitted'] and not audit['pbs']['scheduler_queried']
    assert snapshot(history._base()) == before


@pytest.mark.parametrize('damage,reason', [
    (None, 'autonomy_not_closed'), ('registration', 'study_registration_missing'),
    ('reservation', 'consumption_without_reservation')])
def test_reverse_consumption_preserves_unknown(actual_unknown_resolution, damage, reason, tmp_path):
    cfg, path, _, saved, _, _ = actual_unknown_resolution
    if damage == 'registration':
        next((history._base() / 'autonomy-studies').glob('*.json')).unlink()
    if damage == 'reservation':
        (history._base() / 'autonomy-reservations' / saved['filename']).unlink()
    before = snapshot(history._base()), snapshot(path.parent.parent)
    result = inspect.inspect(cfg, 'a' * 64, tmp_path / 'absent')
    assert {reason, 'dispatch_unresolved'} <= {row['code'] for row in result['findings']}
    assert result['counts']['consumptions'] == 1 and result['reserved_cores'] is None
    assert before == (snapshot(history._base()), snapshot(path.parent.parent))
    assert state.read(path)['state'] == 'unknown' and (path / '.submit-claim').is_file()
    if damage is None:
        row, = records.read_pbs_reservations(cfg)['placements']
        assert (row['state'], row['cores']) == ('unknown', 8)
    else:
        with pytest.raises(ValueError):
            records.read_pbs_reservations(cfg)
