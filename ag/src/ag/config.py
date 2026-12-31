"""Machine-local configuration. Never copy this configuration into a study."""
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import re
import math
import stat
import subprocess
from contextvars import ContextVar
from datetime import date, datetime
import tomllib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

RESOURCE_TIERS = ('mini', 'simple', 'general', 'complex', 'max', 'ultra')
DEFAULT_ROUTING_QUEUE_LIMIT = 2


class ConfigError(ValueError):
    pass


def absolute(value, key, *, remote=False):
    if not isinstance(value, str) or not value or any(c in value for c in '\n\r\x00<>'):
        raise ConfigError(f'Invalid configuration: {key}')
    path = PurePosixPath(value) if remote else Path(value).expanduser()
    if not path.is_absolute() or '..' in path.parts or str(path) == '/':
        raise ConfigError(f'Expected absolute non-root path: {key}')
    if remote and not re.fullmatch(r'/[A-Za-z0-9_./-]+', str(path)):
        raise ConfigError(f'Path cannot be represented safely in PBS directives: {key}')
    return str(path)


def multiwfn_executable(programs):
    """Optional until selected; reject shell syntax while permitting quoted spaces."""
    value = programs.get('multiwfn')
    if isinstance(value, dict) and set(value) == {'root'} and isinstance(value['root'], str):
        value = value['root'].rstrip('/') + '/Multiwfn'
    if (not isinstance(value, str) or not re.fullmatch(r'(?:/|~/)[A-Za-z0-9_./ -]+', value)
            or any(part in ('.', '..', '') for part in value.removeprefix('~/').lstrip('/').split('/'))):
        raise ConfigError('programs.multiwfn requires an absolute or ~/ executable path (or root table)')
    return value


def crest_executable(programs):
    """Resolve the optional independent CREST install; legacy layouts stay valid."""
    if 'crest' not in programs:
        return programs['xtb']['root'] + '/bin/crest'
    value = programs['crest']
    if not isinstance(value, dict) or set(value) != {'executable'}:
        raise ConfigError('programs.crest requires an executable path')
    return absolute(value['executable'], 'programs.crest.executable', remote=True)


def load_config(path=None, *, local_only=False):
    path = Path(path) if path else Path.home() / '.config/ag/config.toml'
    try:
        with path.open('rb') as handle:
            cfg = tomllib.load(handle)
        cfg['local']['studies_root'] = absolute(cfg['local']['studies_root'], 'local.studies_root')
        studies = Path(cfg['local']['studies_root'])
        # Prevent accidentally committing studies into this or another Git checkout.
        if any((p / '.git').exists() for p in (studies, *studies.parents)):
            raise ConfigError('studies_root must be outside a Git checkout')
        cfg['_config_dir'] = str(path.parent)
        cfg['_config_path'] = str(path.absolute())
        validate_approval(cfg)
        validate_routing(cfg)
        link_recheck_settings(cfg)
        if local_only:
            # Local autonomy reads only cache placement and dependency labels;
            # credentials, program paths and scheduler access remain optional.
            return local_monitor_config(cfg)
        if 'clusters' in cfg:
            if not isinstance(cfg['clusters'], dict) or not cfg['clusters']:
                raise ConfigError('Expected nonempty clusters table')
            if cfg.get('ssh', {}).get('host'):
                if 'default' in cfg['clusters']:
                    raise ConfigError('Legacy configuration and clusters.default are ambiguous')
                cfg['clusters']['default'] = {key: cfg[key] for key in ('ssh', 'remote', 'scheduler', 'programs', 'resources')}
                for key in ('allowed_templates', 'display_name', 'display_order', 'scheduler_timezone', 'monitor_interval_seconds', 'incomplete_observe_interval_sec', 'node_targeting', 'relay_group'):
                    if key in cfg:
                        cfg['clusters']['default'][key] = cfg[key]
            for name, cluster in cfg['clusters'].items():
                cluster_name(name)
                validate_cluster(cluster)
        else:
            validate_cluster(cfg)
        return cfg
    except (KeyError, TypeError, OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError('Missing or invalid local configuration') from exc


def cluster_name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', value):
        raise ConfigError('Invalid cluster name')
    return value


def link_recheck_settings(cfg):
    """Local wake settings; retries stay within the existing run deadline."""
    defaults = dict(link_recheck_interval_minutes=30, link_recheck_max_attempts=2)
    section = cfg.get('autonomy', {})
    if not isinstance(section, dict) or set(section) - set(defaults):
        raise ConfigError('Unsupported autonomy configuration field')
    settings = dict(defaults, **section)
    interval = settings['link_recheck_interval_minutes']
    maximum = settings['link_recheck_max_attempts']
    if type(interval) is not int or interval < 1:
        raise ConfigError('autonomy.link_recheck_interval_minutes must be a positive integer')
    if type(maximum) is not int or not 0 <= maximum <= 2:
        raise ConfigError('autonomy.link_recheck_max_attempts must be an integer from 0 to 2')
    return settings


def local_monitor_config(cfg):
    """Strip connection details while retaining all configured cache entries."""
    result = dict(local=cfg['local'], _config_dir=cfg['_config_dir'])
    if 'autonomy' in cfg:
        result['autonomy'] = dict(cfg['autonomy'])

    def metadata(entry):
        if not isinstance(entry, dict):
            raise ConfigError('Expected cluster table')
        value = dict(scheduler=scheduler_kind(entry))
        if 'relay_group' in entry:
            value['relay_group'] = cluster_name(entry['relay_group'])
        return value

    if 'clusters' in cfg:
        entries = cfg['clusters']
        if not isinstance(entries, dict) or not entries:
            raise ConfigError('Expected nonempty clusters table')
        result['clusters'] = {cluster_name(name): metadata(entry) for name, entry in entries.items()}
        if cfg.get('ssh', {}).get('host'):
            if 'default' in entries:
                raise ConfigError('Legacy configuration and clusters.default are ambiguous')
            result['clusters']['default'] = metadata(cfg)
    else:
        # Keep the legacy root cache layout rather than inventing a named one.
        result.update(metadata(cfg))
    return result


def validate_routing(cfg):
    """Catch misspelled entries before advice can silently skip a destination."""
    if 'routing' not in cfg:
        return
    from ag.study import identifier
    names = set(cfg.get('clusters', {'default': cfg}))
    if cfg.get('ssh', {}).get('host'):
        names.add('default')

    def orders(value):
        if not isinstance(value, dict) or set(value) - {'gaussian', 'crest'}:
            raise ConfigError('routing orders only accept gaussian and crest')
        for order in value.values():
            if (not isinstance(order, list) or any(not isinstance(n, str) for n in order)
                    or len(order) != len(set(order)) or set(order) - names):
                raise ConfigError('routing order requires unique configured cluster names')

    section = cfg['routing']
    if not isinstance(section, dict):
        raise ConfigError('routing must be a table')
    orders({k: v for k, v in section.items() if k not in ('studies', 'ladder', 'max_queued_jobs')})
    maximum = section.get('max_queued_jobs', DEFAULT_ROUTING_QUEUE_LIMIT)
    if type(maximum) is not int or maximum < 0:
        raise ConfigError('routing.max_queued_jobs must be a nonnegative integer')
    studies = section.get('studies', {})
    if not isinstance(studies, dict):
        raise ConfigError('routing.studies must be a table')
    for name, value in studies.items():
        try:
            identifier(name)
        except ValueError as exc:
            raise ConfigError('Invalid routing study name') from exc
        orders(value)
    if 'ladder' in section:
        validate_ladder(cfg, section['ladder'])


def validate_ladder(cfg, ladder):
    """Reject typos or unusable resources before a cell can direct preparation.

    This also runs before load_config normalizes legacy cluster tables. It must
    not open SSH configuration, touch studies, or change the supplied table.
    """
    from ag.node_targeting import FRACTIONS, allowed
    required = {'id', 'cluster', 'classes', 'tier', 'condition', 'max_placements'}
    optional = {'nodes', 'node_fraction', 'min_free_cores', 'max_jobs'}
    if not isinstance(ladder, list) or not ladder:
        raise ConfigError('routing.ladder requires a nonempty ordered list of cells')
    entries = dict(cfg.get('clusters', {'default': cfg}))
    if cfg.get('ssh', {}).get('host') and 'default' not in entries:
        entries['default'] = cfg
    ids = set()
    try:
        for cell in ladder:
            if (not isinstance(cell, dict) or not required <= set(cell)
                    or set(cell) - required - optional):
                raise ConfigError('Invalid routing.ladder cell fields')
            cell_id = cell['id']
            if not isinstance(cell_id, str) or not cell_id:
                raise ConfigError('routing.ladder cell IDs must be nonempty strings')
            if cell_id in ids:
                raise ConfigError('routing.ladder cell IDs must be unique')
            ids.add(cell_id)
            name = cluster_name(cell['cluster'])
            if name not in entries:
                raise ConfigError('routing.ladder requires a configured cluster')
            classes = cell['classes']
            if (not isinstance(classes, list) or not classes
                    or any(not isinstance(c, str) for c in classes)
                    or set(classes) - {'main', 'small'}):
                raise ConfigError('routing.ladder classes must contain only main/small values')
            selected = entries[name]
            tier = cell['tier']
            if not isinstance(tier, str) or tier not in RESOURCE_TIERS:
                raise ConfigError('routing.ladder requires a known resource tier')
            resources = selected['resources']
            resource = resources['tiers'].get(tier)
            if (not isinstance(resource, dict) or type(resource.get('cores')) is not int
                    or type(resources.get('max_cores')) is not int
                    or not 1 <= resource['cores'] <= resources['max_cores']
                    or type(resource.get('mem_gb')) is not int or resource['mem_gb'] < 1):
                raise ConfigError('routing.ladder tier must fit the configured single-job limit')
            condition = cell['condition']
            if condition not in ('empty', 'free', 'jobs', 'queue'):
                raise ConfigError('Invalid routing.ladder condition')
            maximum = cell['max_placements']
            if type(maximum) is not int or maximum < 1:
                raise ConfigError('routing.ladder max_placements must be a positive integer')
            if 'main' in classes and maximum > 2:
                raise ConfigError('routing.ladder main-system cells place at most two jobs')
            if condition in ('jobs', 'queue') and maximum != 1:
                raise ConfigError('routing.ladder jobs/queue cells place at most one job')
            if condition == 'free':
                value = cell.get('min_free_cores')
                if type(value) is not int or value < 0:
                    raise ConfigError('routing.ladder min_free_cores must be a nonnegative integer')
            elif 'min_free_cores' in cell:
                raise ConfigError('routing.ladder min_free_cores is only valid for free cells')
            if condition == 'jobs':
                value = cell.get('max_jobs')
                if type(value) is not int or value < 1:
                    raise ConfigError('routing.ladder jobs cells require positive max_jobs')
                if 'nodes' in cell or 'node_fraction' in cell:
                    raise ConfigError('routing.ladder jobs cells cannot target nodes')
            elif 'max_jobs' in cell:
                raise ConfigError('routing.ladder max_jobs is only valid for jobs cells')
            if 'node_targeting' in selected:
                nodes = cell.get('nodes')
                if (not isinstance(nodes, list) or not nodes
                        or any(not isinstance(n, str) for n in nodes)
                        or len(nodes) != len(set(nodes))):
                    raise ConfigError('routing.ladder targeting requires ordered unique nodes')
                if cell.get('node_fraction') not in FRACTIONS:
                    raise ConfigError('routing.ladder targeting requires a supported node_fraction')
                for node in nodes:
                    allowed(selected, node)
            elif 'nodes' in cell or 'node_fraction' in cell:
                raise ConfigError('routing.ladder nodes require an enabled targeting policy')
    except (KeyError, TypeError, AttributeError) as exc:
        raise ConfigError('Missing or invalid routing.ladder resource configuration') from exc
    except ValueError as exc:
        if isinstance(exc, ConfigError):
            raise
        raise ConfigError('Invalid routing.ladder node policy') from exc


def validate_cancel_policy(policy):
    from ag.approval import ACTIVE_CANCEL_STATES, timestamp
    from ag.study import identifier

    required = {'studies', 'clusters', 'allowed_states', 'quote', 'set_at'}
    if not isinstance(policy, dict) or set(policy) - {'expires_at'} != required:
        raise ValueError('Expected studies, clusters, allowed_states, quote, set_at and optional expires_at')
    for key, validate in (('studies', identifier), ('clusters', cluster_name)):
        values = policy[key]
        if not isinstance(values, list) or not values:
            raise ValueError(f'Cancel policy {key} requires a nonempty list of exact names')
        for value in values:
            try:
                validate(value)
            except ValueError as exc:
                raise ValueError(f'Cancel policy {key} requires exact names without wildcards') from exc
    states = policy['allowed_states']
    allowed = (*ACTIVE_CANCEL_STATES, 'scheduler_residue')
    if not isinstance(states, list) or not states or any(value not in allowed for value in states):
        raise ValueError('Cancel policy allowed_states requires a nonempty list of submitted, running, stalled or scheduler_residue')
    if not isinstance(policy['quote'], str) or not policy['quote'].strip():
        raise ValueError('Cancel policy quote must not be empty')
    expires = None
    for key in ('set_at', 'expires_at'):
        if key not in policy:
            continue
        value = policy[key]
        try:
            parsed = timestamp(value.isoformat() if isinstance(value, datetime) else value)
        except ValueError as exc:
            raise ValueError(f'Invalid cancel policy {key}: {exc}') from exc
        if key == 'expires_at':
            expires = parsed
    return expires


def validate_approval(cfg):
    """Reject misspelled/unbounded policies before they can authorize a job."""
    if 'approval' not in cfg:
        return
    from ag.approval import timestamp, walltime_seconds
    from ag.node_targeting import node_name
    from ag.render import declaration
    from ag.study import identifier
    try:
        section = cfg['approval']
        if (not isinstance(section, dict) or not section
                or set(section) - {'policies', 'autonomous_policies', 'cancel_policies'}):
            raise ValueError('Expected approval.policies, approval.autonomous_policies or approval.cancel_policies table')
        policies = section.get('policies', {})
        if not isinstance(policies, dict):
            raise ValueError('Expected approval.policies table')
        for name, policy in policies.items():
            cluster_name(name)
            if not isinstance(policy, dict) or set(policy) - {'allowed_nodes', 'allow_relaxed'} != {
                    'studies', 'templates', 'clusters', 'max_cores_per_job',
                    'max_walltime', 'quote', 'set_at'}:
                raise ValueError('Invalid approval policy fields')
            for key, validate in (('studies', identifier), ('templates', declaration), ('clusters', cluster_name)):
                values = policy[key]
                if (not isinstance(values, list) or not values
                        or any(not isinstance(v, str) for v in values) or len(values) != len(set(values))):
                    raise ValueError('Policy lists must be nonempty unique names')
                for value in values:
                    validate(value)  # Exact names only; no glob/regex patterns.
            if type(policy.get('allow_relaxed', False)) is not bool:
                raise ValueError('Policy allow_relaxed must be boolean')
            allowed_nodes = policy.get('allowed_nodes', {})
            if not isinstance(allowed_nodes, dict) or not allowed_nodes.keys() <= set(policy['clusters']):
                raise ValueError('Policy allowed_nodes must map listed clusters to node lists')
            for names in allowed_nodes.values():
                if not isinstance(names, list):
                    raise ValueError('Policy allowed_nodes requires a list for each cluster')
                if len({node_name(name) for name in names}) != len(names):
                    raise ValueError('Policy allowed_nodes requires unique node names per cluster')
            if type(policy['max_cores_per_job']) is not int or policy['max_cores_per_job'] < 1:
                raise ValueError('Policy max_cores_per_job must be a positive integer')
            walltime_seconds(policy['max_walltime'])
            if not isinstance(policy['quote'], str) or not policy['quote'].strip():
                raise ValueError('Policy quote must not be empty')
            timestamp(policy['set_at'])
        cancel_policies = section.get('cancel_policies', {})
        if not isinstance(cancel_policies, dict):
            raise ValueError('Expected approval.cancel_policies table')
        for name, policy in cancel_policies.items():
            cluster_name(name)
            try:
                validate_cancel_policy(policy)
            except ValueError as exc:
                raise ValueError(f'approval.cancel_policies.{name}: {exc}') from exc
        if 'autonomous_policies' in section:
            from ag.autonomy_policy import validate_policies
            validate_policies(section['autonomous_policies'])
    except (ValueError, TypeError, KeyError) as exc:
        raise ConfigError(f'Invalid approval configuration: {exc}') from exc


def scheduler_kind(cfg):
    value = cfg.get('scheduler', {})
    return 'pbs' if isinstance(value, dict) else value


def resolve_tier(cfg, tier=None):
    """Resolve only the selected entry's default for a new preparation."""
    resources = cfg['resources']
    if tier is None:
        if 'default_tier' not in resources:
            raise ConfigError('Select --tier or configure resources.default_tier for this cluster')
        tier = resources['default_tier']
        if not isinstance(tier, str) or tier not in RESOURCE_TIERS or tier not in resources['tiers']:
            raise ConfigError('resources.default_tier must name a configured resource tier')
    if tier not in RESOURCE_TIERS:
        raise ConfigError('Invalid resource tier')
    if tier not in resources['tiers']:
        raise ConfigError('Resource tier is not configured for this cluster')
    return tier


def validate_job_resources(cfg, cores, mem_gb):
    if type(cores) is not int or cores < 1:
        raise ConfigError('cores must be a positive integer')
    if cores > cfg['resources']['max_cores']:
        raise ConfigError('Single job exceeds max_cores')
    if type(mem_gb) is not int or mem_gb < 1:
        raise ConfigError('mem_gb must be a positive integer')
    if scheduler_kind(cfg) == 'pbs' and mem_gb > cfg['resources'].get('pbs_max_mem_gb', 120):
        raise ConfigError('Single job exceeds resources.pbs_max_mem_gb')


def prepare_resources(cfg, tier=None, cores=None, mem_gb=None):
    custom = cores is not None or mem_gb is not None
    if tier is not None or cores is None or mem_gb is None:
        tier = resolve_tier(cfg, tier)
        base = cfg['resources']['tiers'][tier]
        cores = base['cores'] if cores is None else cores
        mem_gb = base['mem_gb'] if mem_gb is None else mem_gb
    validate_job_resources(cfg, cores, mem_gb)
    return 'custom' if custom else tier, dict(cores=cores, mem_gb=mem_gb)


def walltime_seconds(value):
    """Reuse the existing positive-duration parser for local resource advice."""
    from ag.approval import walltime_seconds as parse
    return parse(value)


def _max_walltime_seconds(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{2,4}:[0-5][0-9]:[0-5][0-9]', value):
        raise ConfigError('resources.max_walltime must be positive HH:MM:SS')
    try:
        return walltime_seconds(value)
    except ValueError as exc:
        raise ConfigError('resources.max_walltime must be positive HH:MM:SS') from exc


def validate_walltime(cfg, value):
    """Apply the entry's optional hard limit without creating any artifacts."""
    requested = walltime_seconds(value)
    if 'max_walltime' in cfg['resources']:
        maximum = _max_walltime_seconds(cfg['resources']['max_walltime'])
        if requested > maximum:
            raise ConfigError('walltime exceeds resources.max_walltime')


PBS_SHORT_OBSERVATION_SECONDS = 10


def incomplete_observe_interval(cfg):
    value = cfg.get('incomplete_observe_interval_sec', 15)
    if type(value) is not int or value < PBS_SHORT_OBSERVATION_SECONDS:
        raise ConfigError('incomplete_observe_interval_sec must be an integer of at least '
                          f'{PBS_SHORT_OBSERVATION_SECONDS} seconds')
    return value


def validate_cluster(cfg):
    if 'incomplete_observe_interval_sec' in cfg:
        if scheduler_kind(cfg) != 'pbs':
            raise ConfigError('incomplete_observe_interval_sec is only supported for PBS')
        incomplete_observe_interval(cfg)
    if 'relay_group' in cfg:
        try:
            cluster_name(cfg['relay_group'])
        except ConfigError as exc:
            raise ConfigError('relay_group must be a nonempty local identifier') from exc
    if 'connect_timeout_seconds' in cfg.get('ssh', {}):
        value = cfg['ssh']['connect_timeout_seconds']
        if type(value) is not int or not 15 <= value <= 60:
            raise ConfigError('ssh.connect_timeout_seconds must be an integer from 15 to 60')
    if 'monitor_interval_seconds' in cfg:
        value = cfg['monitor_interval_seconds']
        if type(value) is not int or not 30 <= value <= 600:
            raise ConfigError('monitor_interval_seconds must be an integer from 30 to 600')
    if 'display_order' in cfg and type(cfg['display_order']) is not int:
        raise ConfigError('display_order must be an integer')
    if 'display_name' in cfg:
        value = cfg['display_name']
        if not isinstance(value, str) or not 1 <= len(value) <= 32 or not value.isprintable():
            raise ConfigError('display_name must contain 1–32 printable characters')
    scheduler = scheduler_kind(cfg)
    if scheduler not in ('pbs', 'slurm'):
        raise ConfigError('scheduler must be pbs or slurm')
    from ag.node_targeting import validate_policy
    validate_policy(cfg)
    if 'scheduler_timezone' in cfg:
        if scheduler != 'pbs':
            raise ConfigError('scheduler_timezone is only supported for PBS')
        value = cfg['scheduler_timezone']
        if not isinstance(value, str):
            raise ConfigError('scheduler_timezone must be an IANA timezone name')
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ConfigError('scheduler_timezone must be a valid IANA timezone name') from exc
    # Named PBS configs use scheduler="pbs" plus queue; legacy retains its table.
    if scheduler == 'pbs' and cfg.get('scheduler') == 'pbs':
        cfg['scheduler'] = {'queue': cfg['queue']}
    allowed = cfg.get('allowed_templates')
    gaussian_only = (isinstance(allowed, list) and bool(allowed)
                     and all(t in ('gaussian', 'gaussian-cp', 'formchk') for t in allowed))
    has_xtb = 'xtb' in cfg['programs']
    if not has_xtb and not gaussian_only:
        raise ConfigError('programs.xtb.root is required unless allowed_templates contains only Gaussian templates')
    if not has_xtb and 'crest' in cfg['programs']:
        raise ConfigError('programs.crest requires programs.xtb.root')
    paths = [
        ('ssh', 'config_file', False), ('remote', 'allowed_root', True),
        ('remote', 'ag_root', True), ('programs.gaussian', 'g16root', True),
    ]
    if has_xtb:
        paths.append(('programs.xtb', 'root', True))
    for section, key, remote in paths:
        target = cfg
        for part in section.split('.'):
            target = target[part]
        target[key] = absolute(target[key], f'{section}.{key}', remote=remote)
    for section, key in [('ssh', 'host')] + ([('scheduler', 'queue')] if scheduler == 'pbs' else []):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', cfg[section][key]):
            raise ConfigError(f'Invalid configuration: {section}.{key}')
    if cfg['remote']['ag_root'] != cfg['remote']['allowed_root'] + '/ag':
        raise ConfigError('remote.ag_root must equal remote.allowed_root/ag')
    if has_xtb:
        crest_executable(cfg['programs'])
    limit = cfg['resources']['max_cores']
    if type(limit) is not int or limit < 1:
        raise ConfigError('max_cores must be a positive integer')
    committed = cfg['resources'].get('max_committed_cores', limit)
    if type(committed) is not int or committed < limit:
        raise ConfigError('max_committed_cores must be an integer >= max_cores')
    cfg['resources']['max_committed_cores'] = committed
    for key in ('max_queued_cores', 'scheduler_max_running_cores'):
        if key in cfg['resources']:
            value = cfg['resources'][key]
            if type(value) is not int or value < 1:
                raise ConfigError(f'{key} must be a positive integer')
    memory_limit = cfg['resources'].get('pbs_max_mem_gb', 120)
    if 'pbs_max_mem_gb' in cfg['resources']:
        if scheduler != 'pbs':
            raise ConfigError('resources.pbs_max_mem_gb is only supported for PBS')
        if type(memory_limit) is not int or memory_limit < 1:
            raise ConfigError('resources.pbs_max_mem_gb must be a positive integer')
    if 'max_walltime' in cfg['resources']:
        _max_walltime_seconds(cfg['resources']['max_walltime'])
    tiers = cfg['resources']['tiers']
    if not isinstance(tiers, dict) or not all(name in tiers for name in RESOURCE_TIERS[:4]):
        raise ConfigError('Resource tiers require mini, simple, general and complex')
    for name in RESOURCE_TIERS:
        if name not in tiers:
            continue
        tier = tiers[name]
        if not isinstance(tier, dict):
            raise ConfigError(f'Invalid resource tier: {name}')
        if (type(tier['cores']) is not int or not 1 <= tier['cores'] <= limit
                or type(tier['mem_gb']) is not int or tier['mem_gb'] < 1
                or (scheduler == 'pbs' and tier['mem_gb'] > memory_limit)):
            raise ConfigError(f'Invalid resource tier: {name}')
    if 'default_tier' in cfg['resources']:
        resolve_tier(cfg)
    if not Path(cfg['ssh']['config_file']).is_file():
        raise ConfigError('SSH configuration file does not exist')
    if 'allowed_templates' in cfg:
        from ag.render import declaration
        allowed_templates = cfg['allowed_templates']
        if not isinstance(allowed_templates, list) or any(not isinstance(t, str) for t in allowed_templates):
            raise ConfigError('allowed_templates must be a list of reviewed template names')
        for template in allowed_templates:
            try:
                declaration(template)
            except ValueError as exc:
                raise ConfigError('allowed_templates contains an unknown template') from exc

    if scheduler == 'slurm':
        from ag.node_targeting import slurm_denied_nodes
        slurm_denied_nodes(cfg)
        for key in ('partition', 'account', 'qos'):
            if key in cfg and (not isinstance(cfg[key], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', cfg[key])):
                raise ConfigError(f'Invalid Slurm {key}')
        allowed = {'scheduler', 'ssh', 'remote', 'programs', 'resources', 'partition', 'account', 'qos', 'expires', 'allowed_templates', 'display_name', 'display_order', 'monitor_interval_seconds', 'relay_group', 'denied_nodes'}
        if set(cfg) - allowed:
            raise ConfigError('Unsupported Slurm configuration field')
    if 'expires' in cfg:
        value = cfg['expires']
        if isinstance(value, date):
            value = value.isoformat()
        if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            raise ConfigError('expires must be YYYY-MM-DD')
        date.fromisoformat(value)
        cfg['expires'] = value
    budget = cfg['resources'].get('budget_core_hours')
    if budget is not None and (type(budget) not in (int, float) or not math.isfinite(budget) or budget <= 0):
        raise ConfigError('budget_core_hours must be a positive finite number')
    if 'multiwfn' in cfg['programs']:
        multiwfn_executable(cfg['programs'])
    if scheduler == 'pbs':
        return  # Preserve legacy PBS handling of unused program config fields.
    gaussian = cfg['programs']['gaussian']
    if set(gaussian) - {'g16root', 'modules', 'module_init', 'environment'}:
        raise ConfigError('Unsupported Gaussian environment field')
    if 'environment' in gaussian:
        if gaussian['environment'] != 'scnet-a03':
            raise ConfigError('Unsupported Gaussian environment')
        # The platform env.sh writes outside ag_root and resets scratch.
        # This fixed template must not source it via module initialization.
        if gaussian.get('module_init') or gaussian.get('modules'):
            raise ConfigError('scnet-a03 uses its fixed environment without module setup')
    modules = gaussian.get('modules', [])
    if not isinstance(modules, list) or any(not isinstance(m, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./+-]*', m) or '..' in m for m in modules):
        raise ConfigError('Invalid Gaussian module name')
    if 'module_init' in gaussian:
        gaussian['module_init'] = absolute(gaussian['module_init'], 'programs.gaussian.module_init', remote=True)


def select_cluster(cfg, name='default'):
    cluster_name(name)
    if '_cluster' in cfg:
        if cfg['_cluster'] != name:
            raise ConfigError('Transport/configuration cluster mismatch')
        return cfg
    if 'clusters' in cfg:
        if name not in cfg['clusters']:
            raise ConfigError(f'Cluster is not configured: {name}')
        selected = dict(cfg['clusters'][name])
        selected.update(local=cfg['local'], _config_dir=cfg['_config_dir'])
        if '_config_path' in cfg:
            selected['_config_path'] = cfg['_config_path']
        if 'approval' in cfg:
            selected['approval'] = cfg['approval']
        if 'autonomy' in cfg:
            selected['autonomy'] = cfg['autonomy']
        selected['_cluster_entries'] = cfg['clusters']
    else:
        if name != 'default':
            raise ConfigError(f'Cluster is not configured: {name}')
        selected = dict(cfg)
    selected['_cluster'] = name
    return selected


def cluster_identity(cfg):
    """Only explicit SSH configuration identity may share an admission cap."""
    return (scheduler_kind(cfg), Path(cfg['ssh']['config_file']).expanduser().resolve(),
            cfg['ssh']['host'])


def shared_clusters(cfg):
    """Selected entry plus peers on the same scheduler and SSH login alias.

    Keep ledgers separate; the selected entry carries the other configuration
    entries so for_manifest() cannot accidentally discard the shared cap.
    """
    name = cfg.get('_cluster', 'default')
    entries = dict(cfg.get('_cluster_entries', {name: cfg}))
    entries[name] = cfg
    identity = cluster_identity(cfg)
    return {other: dict(entry, local=cfg['local'], _config_dir=cfg['_config_dir'], _cluster=other)
            for other, entry in sorted(entries.items()) if cluster_identity(entry) == identity}


def expanded_account(selected, identity):
    from ag import approval
    return approval.digest({'scheduler': scheduler_kind(selected), 'ssh': list(identity)})


def register_account(groups, entry, account):
    """One expanded login must have exactly one explicit quota identity."""
    from ag.budget import Issue
    explicit = cluster_identity(entry)
    if groups.setdefault(account, explicit) != explicit:
        raise Issue.ACCOUNT_IDENTITY_UNMERGED.mark(
            ConfigError('Equivalent accounts use unmerged cluster identities; use one verified SSH identity'))


# A transport may supply its own execution policy (including timeouts).
# Isolate local witness lookups without changing monitor or audit expansion.
_pending_run = subprocess.run
_expansion_runner = ContextVar('ag_expansion_runner', default=None)


def pending_account(cfg):
    """Check the expanded login independently of the explicit quota group."""
    from ag import autonomy_submission as records
    token = _expansion_runner.set(_pending_run)
    try:
        groups = {}
        account = records.account_identity(cfg)
        register_account(groups, cfg, account)
        for name, peer in cfg.get('_cluster_entries', {}).items():
            if name == cfg['_cluster'] or scheduler_kind(peer) != scheduler_kind(cfg):
                continue
            if cluster_identity(peer) != cluster_identity(cfg):
                register_account(groups, peer, records.account_identity(peer))
        return account
    finally:
        _expansion_runner.reset(token)


@dataclass(frozen=True)
class PBSAccountGroup:
    purpose: str
    target: str
    peers: frozenset
    account_sha256: str
    explicit: tuple
    servers: frozenset
    roots: frozenset


def pbs_account_group(selected, *, purpose, identity=None):
    """A server suffix is an endpoint constraint, never a quota or login key."""
    from ag import autonomy_submission as records
    from ag.budget import Issue
    if scheduler_kind(selected) != 'pbs' or purpose not in ('routine_target', 'global_audit', 'publishing'):
        raise ConfigError('Invalid PBS verification purpose')
    peers = shared_clusters(selected)
    name = selected.get('_cluster', 'default')
    account = records.account_identity(selected) if identity is None else expanded_account(selected, identity)
    if purpose == 'routine_target':
        groups = {}
        register_account(groups, selected, account)
        for other, entry in selected.get('_cluster_entries', {}).items():
            if scheduler_kind(entry) != 'pbs' or other == name:
                continue
            login = records.account_identity(entry)
            register_account(groups, entry, login)
            if (other in peers) != (login == account):
                raise Issue.ACCOUNT_IDENTITY_UNVERIFIED.mark(ConfigError('Inconsistent PBS login group'))
    servers = frozenset(policy['server'] for entry in peers.values()
                        if (policy := entry.get('node_targeting', {}).get('occupied_policy')))
    return PBSAccountGroup(purpose, name, frozenset(peers), account, cluster_identity(selected), servers,
                           frozenset(entry['remote']['ag_root'] for entry in peers.values()))


def committed_cap(cfg):
    return min(entry['resources'].get('max_committed_cores', entry['resources']['max_cores'])
               for entry in shared_clusters(cfg).values())


def optional_resource_caps(cfg):
    """Peer entries cannot bypass an explicitly configured queue allowance.

    The scheduler running limit is advisory metadata, never an ag guarantee.
    """
    entries = shared_clusters(cfg).values()
    result = {}
    for key in ('max_queued_cores', 'scheduler_max_running_cores'):
        values = [entry['resources'][key] for entry in entries if key in entry['resources']]
        if values:
            result[key] = min(values)
    return result


def shared_cap_summary(cfg):
    entries = shared_clusters(cfg)
    if len(entries) == 1:
        return ''
    limits = ', '.join(f"{name}={entry['resources'].get('max_committed_cores', entry['resources']['max_cores'])}"
                       for name, entry in entries.items())
    return f'同集群入口共享总上限 {committed_cap(cfg)} 核（取最小值；{limits}）'


def unmerged_clusters(cfg):
    candidates = {name: entry for name, entry in cfg.get('_cluster_entries', {}).items()
                  if scheduler_kind(entry) == scheduler_kind(cfg)
                  and cluster_identity(entry) != cluster_identity(cfg)}
    if not candidates:
        return []
    identity = ssh_identity(cfg)
    if identity is None:
        return []
    return sorted(name for name, entry in candidates.items() if ssh_identity(entry) == identity)


_SSH_IDENTITIES = {}
_DYNAMIC_SSH_CONFIG = re.compile(rb'\s*["\']?(?:include|match|canonicaldomains|canonicalize)', re.I)
_CANONICALIZATION_OFF = re.compile(
    rb'[ \t]*canonicalizehostname(?:[ \t]*=[ \t]*|[ \t]+)(?:no|"no")[ \t]*\r?', re.I)


def _ssh_config_stamp(info):
    if not stat.S_ISREG(info.st_mode):
        raise OSError('SSH config must be a regular file')
    return info.st_mtime_ns, info.st_size, info.st_ctime_ns, info.st_dev, info.st_ino


def _ssh_config_snapshot(path):
    resolved = path.resolve(strict=True)
    fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as handle:
        stamp = _ssh_config_stamp(os.fstat(fd))
        data = handle.read()
        if _ssh_config_stamp(os.fstat(fd)) != stamp:
            raise OSError('SSH config changed during read')
    # Both monitor projection and admission reuse require every stanza to be
    # static. Split only on LF so an embedded CR cannot hide a trailing token.
    cacheable = all(not _DYNAMIC_SSH_CONFIG.match(line) or _CANONICALIZATION_OFF.fullmatch(line)
                    for line in data.split(b'\n'))
    return resolved, (*stamp, sha256(data).digest()), cacheable


def ssh_identity(cfg):
    """Re-expand the local SSH identity for each independent account observation."""
    try:
        config_file = Path(cfg['ssh']['config_file']).expanduser()
        host = cfg['ssh']['host']
        snapshot = _ssh_config_snapshot(config_file)
        expand = _expansion_runner.get() or subprocess.run
        result = expand(
            ['ssh', '-G', '-F', str(config_file), host],
            capture_output=True, text=True, timeout=15)
        if result.returncode:
            return None
        fields = {}
        for line in result.stdout.splitlines():
            parts = line.split()
            if parts and parts[0] in ('hostname', 'port', 'user'):
                if len(parts) != 2 or parts[0] in fields:
                    return None
                fields[parts[0]] = parts[1]
        if set(fields) != {'hostname', 'port', 'user'} or not fields['port'].isdigit():
            return None
        port = int(fields['port'])
        if not 1 <= port <= 65535:
            return None
        if _ssh_config_snapshot(config_file) != snapshot:
            return None
        return fields['hostname'].lower(), port, fields['user']
    except (OSError, RuntimeError, subprocess.TimeoutExpired, UnicodeError, KeyError, TypeError):
        return None


def cached_ssh_identity(cfg):
    """Reuse static SSH expansion for repeated admission lookups during submit."""
    try:
        config_file = Path(cfg['ssh']['config_file']).expanduser()
        resolved, fingerprint, cacheable = _ssh_config_snapshot(config_file)
        key = resolved, cfg['ssh']['host']
        if not cacheable:
            # Include, Match and canonicalization can depend on external state.
            return ssh_identity(cfg)
        cached = _SSH_IDENTITIES.get(key)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
        identity = ssh_identity(cfg)
        if identity is not None and _ssh_config_snapshot(config_file) == (resolved, fingerprint, cacheable):
            _SSH_IDENTITIES[key] = fingerprint, identity
            return identity
    except (OSError, RuntimeError, KeyError, TypeError):
        pass
    return None


def for_manifest(cfg, manifest):
    try:
        selected = select_cluster(cfg, manifest.get('cluster', 'default'))
        if scheduler_kind(selected) != manifest.get('scheduler', 'pbs'):
            raise ConfigError('Scheduler changed since preparation')
        return selected
    except ValueError as exc:
        raise ConfigError(f'Attempt {manifest.get("attempt_id", "<unknown>")}: {exc}') from exc
