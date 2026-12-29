"""Read local cache, study ownership and deployment provenance without SSH."""
import os
from pathlib import Path
import sys

import ag
from ag import autonomy, link_health, locks, study


_SKILLS = ('auto-g16-study', 'auto-g16-recipes', 'auto-g16-structures', 'auto-g16-literature',
           'auto-g16-chemdraw-structures', 'auto-g16-gaussian-learning-library')


def _installed_skills(package):
    installed = Path.home() / '.codex' / 'skills'
    expected = package.parents[3] / 'skills-next'
    result = []
    for name in _SKILLS:
        entry = installed / name
        resolved = None
        try:
            if entry.is_symlink():
                resolved = entry.resolve()
                status = 'linked' if (resolved / 'SKILL.md').is_file() else 'broken'
            else:
                status = 'not_linked' if entry.exists() else 'missing'
        except (OSError, RuntimeError):
            status = 'unreadable'
        result.append(dict(name=name, path=str(entry), status=status,
                           target=str(resolved) if resolved else None,
                           matches_checkout=(resolved == expected / name if status == 'linked' else None)))
    return result


def _study_summary(cfg, root, now):
    row = dict(study_id=root.name, phase='manual', lease=None, manual_writers=[])
    if os.path.lexists(root / 'autonomy'):
        try:
            current = autonomy.status(cfg, root.name)['state']
            row['phase'] = current['phase']
            lease = current['lease']
            if lease is not None:
                keys = ('run_id', 'owner', 'expires_at', 'run_until', 'observe_only')
                row['lease'] = {key: lease[key] for key in keys if key in lease}
                row['lease'].update(active=now < lease['expires_at'], wake_active=now < lease['run_until'])
        except (OSError, ValueError, KeyError, TypeError):
            row.update(phase='unreadable', lease=None)
    try:
        row['operation_active'] = locks.operation_active(root)
    except (OSError, ValueError):
        row['operation_active'] = None
    try:
        writers = autonomy.manual_writers(cfg, root.name)['writers']
        row['manual_writers'] = [{key: writer[key] for key in ('writer_id', 'state', 'action', 'started_at')}
                                 for writer in writers if writer['state'] in ('active', 'stale')]
        if any(writer['state'] == 'origin_unverified' for writer in writers):
            row['manual_writers_status'] = 'origin_unverified'
            if not row['manual_writers']:
                row['manual_writers'] = None
    except (OSError, ValueError, KeyError, TypeError):
        row.update(manual_writers=None, manual_writers_status='invalid_evidence')
    return row


def summarize(cfg, study_name=None):
    package = Path(ag.__file__).resolve()
    versions = autonomy.versions()
    invoked = Path(sys.argv[0])
    executable = str(invoked.absolute()) if invoked.name == 'ag' else None
    monitor = link_health.read(cfg)
    root = Path(cfg['local']['studies_root'])
    if study_name is not None:
        target = study.locate(cfg, study_name)
        if not study.local_path(target, target / 'study.md').is_file():
            raise ValueError('Study not found')
        studies = [target]
    else:
        studies = [path.parent for path in sorted(root.glob('*/study.md'))
                   if not path.parent.is_symlink() and not path.is_symlink() and path.is_file()]
    return dict(schema='ag-overview/1', monitor=monitor,
                studies=[_study_summary(cfg, path, monitor['observed_at']) for path in studies],
                runtime=dict(ag_executable=executable, python_executable=sys.executable,
                             ag_file=str(package), version=ag.__version__,
                             git_commit=versions['git_commit'], git_dirty=versions['dirty'],
                             deployed_skills=_installed_skills(package)))
