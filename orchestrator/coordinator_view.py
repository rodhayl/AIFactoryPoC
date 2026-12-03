"""Retained coordinator destinations/mailboxes, not a new owner or discovery path."""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit


from .acp_backends import LABELS as ACP_LABELS, LAUNCHERS, PROVIDERS, public_profile
from .acp_observations import last_check
from .execution_backends import STRUCTURED

BACKENDS = {**ACP_LABELS, 'codex': 'Coordinador externo · Codex nativo',
            'herdr': 'Herdr · compatibilidad', 'control': 'CONTROL · compatibilidad'}


def backend_label(value):
    return BACKENDS.get(value, 'Backend no acreditado')


def transport_label(value):
    return {'local': 'Local al coordinador', 'https': 'Puente remoto HTTPS'}.get(value, 'Transporte no acreditado')


def repository_identity(value):
    """No endpoint credentials, local paths, query strings or fragments in the GUI."""
    if not isinstance(value, str):
        return None
    if value.startswith('https://'):
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError:
            return None
        if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            return None
        host, path = parsed.hostname.lower(), parsed.path.strip('/')
        if port not in (None, 443):
            host += ':' + str(port)
    else:
        match = re.fullmatch(r'[A-Za-z0-9_.-]+@([A-Za-z0-9.-]+):([A-Za-z0-9_./-]+)', value)
        if not match:
            return None
        host, path = match.group(1).lower(), match.group(2).strip('/')
    path = path.removesuffix('.git')
    if not path or '..' in path.split('/'):
        return None
    return host + '/' + (path.lower() if host == 'github.com' else path)


def destination_href(machine_id, target):
    return '/machines/' + quote(machine_id, safe='') + '/jobs?' + urlencode({'target': target}) + '#remote-job-form'


def acp_profiles(cfg, machines, db=None):
    """Project configured profiles and link only authorized, verified destinations."""
    from .remote_web import capability_targets
    ready = {(machine['id'], target['project_id'], target['agent_id'], target['thread_id'],
              target['backend'], target['profile']): target['value']
             for machine in machines if machine['status'] == 'ready' and machine.get('transport') == 'local'
             for target in capability_targets(machine, cfg)}
    rows = []
    for binding in getattr(cfg, 'local_project_bridges', ()):
        if not binding.acp:
            continue
        name = Path(binding.acp).name
        backend, profile = LAUNCHERS[name], public_profile(name)
        key = binding.machine_id, binding.project_id, binding.agent_id, binding.thread_id, backend, profile
        provider = PROVIDERS[backend]
        project = cfg.projects.get(binding.project_id)
        rows.append({'id': binding.machine_id, 'profile': profile, 'provider': provider.label,
                     'project': project.label if project else binding.project_id,
                     'project_id': binding.project_id, 'agent_id': binding.agent_id,
                     'unbound': not binding.thread_id, 'enabled': binding.enabled,
                     'href': destination_href(binding.machine_id, ready[key])
                             if key in ready and binding.enabled and binding.dispatch_enabled else '',
                     'check': last_check(db, binding)})
    return rows


def snapshot(cfg, machines=(), channels=None, bridge_rows=(), filters=None, *, db=None):
    from .remote_web import capability_targets
    states = {row['project_id']: dict(row) for row in bridge_rows}
    destinations, mailboxes, groups = [], [], {}
    for machine in machines:
        for target in capability_targets(machine, cfg):
            pid, aid = target['project_id'], target['agent_id']
            destinations.append({**target, 'machine_id': machine['id'], 'machine_label': machine['label'],
                'project_label': cfg.projects[pid].label if pid in cfg.projects else pid,
                'agent_label': cfg.agents[aid].label if aid in cfg.agents else aid,
                'status': machine['status'],
                'href': destination_href(machine['id'], target['value'])})
    for pid, channel in (channels if channels is not None else cfg.remote_git_channels).items():
        state = states.get(pid, {})
        repository = repository_identity(channel.remote_url)
        row = {'project_id': pid, 'repository': repository or 'Repositorio no verificable',
               'input_branch': channel.branch, 'input_path': channel.control_path,
               'results_branch': channel.results_branch, 'results_dir': channel.results_dir,
               'machine_id': channel.machine_id, 'agent_id': channel.agent_id, 'thread_id': channel.thread_id,
               'enabled': bool(state.get('enabled', channel.enabled)),
               'status': state.get('status', 'Sin observación retenida')}
        mailboxes.append(row)
        if repository:
            groups.setdefault(repository, []).append(pid)
    filters = filters or {}
    destinations = [row for row in destinations
        if (not filters.get('project') or row['project_id'] == filters['project'])
        and (not filters.get('agent') or row['agent_id'] == filters['agent'])
        and (not filters.get('q') or filters['q'].lower() in ' '.join(str(row[key]) for key in
             ('machine_id', 'machine_label', 'project_id', 'project_label', 'agent_id', 'agent_label', 'thread_id')).lower())]
    destinations.sort(key=lambda row: (row['backend'] not in STRUCTURED, row['project_id'], row['machine_id'], row['thread_id']))
    return {'destinations': destinations, 'mailboxes': mailboxes, 'acp_profiles': acp_profiles(cfg, machines, db),
            'mailbox_groups': [{'repository': repository, 'projects': projects}
                               for repository, projects in groups.items()],
            'external_count': sum(row['backend'] in STRUCTURED for row in destinations),
            'legacy_count': sum(row['backend'] not in STRUCTURED for row in destinations)}


def control_owner_agent(cfg, pid, binding):
    # Bridge.source is the producer origin, not generally an Inbox source ID.
    # Match the configured CONTROL receipt source by origin AND exact owner thread.
    agents = {source.agent_id for source in getattr(cfg, 'inbound_sources', {}).values()
              if source.project_id == pid and source.kind == 'bridge'
              and source.thread_id == binding.thread_id
              and (source.expected_source == binding.source or source.id == binding.source)}
    return next(iter(agents)) if len(agents) == 1 else None


def control_destinations(cfg, machines, bridge_rows, native_activity=None):
    """CONTROL owners missing from the machine registry; retained metadata only."""
    registered = {pid for machine in machines for pid in machine.get('projects', [])}
    states = {row['project_id']: row for row in bridge_rows}
    result = []
    for pid, binding in getattr(cfg, 'bridges', {}).items():
        project = cfg.projects.get(pid)
        if pid in registered or not project or project.mode != 'control':
            continue
        state = states.get(pid, {})
        aid = control_owner_agent(cfg, pid, binding) or ''
        result.append({'project_id': pid, 'label': project.label,
                       'agent_id': aid, 'thread_id': binding.thread_id,
                       'enabled': state.get('enabled') is True or state.get('enabled') == 1,
                       'channel_observed': bool(state),
                       'last_contact': state.get('last_contact'),
                       'href': '/projects/' + quote(pid, safe='') + '/control',
                       'native_activity': (native_activity or {}).get(pid)})
    return result


def retained_control_activity(cfg, db):
    """Own-thread metadata already read by Inbox; no RPC or product access."""
    import json
    import math
    result = {}
    if db is None:
        return result
    for pid, bridge in getattr(cfg, 'bridges', {}).items():
        expected_agent = control_owner_agent(cfg, pid, bridge)
        candidates = [source for source in getattr(cfg, 'inbound_sources', {}).values()
                      if source.project_id == pid and source.kind == 'codex' and source.enabled
                      and source.agent_id == expected_agent and source.thread_id == bridge.thread_id]
        if len(candidates) != 1:
            continue
        source = candidates[0]
        row = db.one('SELECT status,error,checkpoint,refreshed_at FROM inbound_sources WHERE source_key=?',
                     (source.key(cfg),))
        if row is None or row['status'] not in ('MORE', 'CURRENT_SNAPSHOT') or row['error']:
            continue
        try:
            checkpoint = json.loads(row['checkpoint'])
            phase = checkpoint.get('activity', {}).get('phase')
            if phase is None:
                # Existing item-mode latest scan already pins the latest native
                # turn status. History scans and message phases are never used.
                status = checkpoint.get('paging', {}).get('latest', {}).get('scan', {}).get('status')
                phase = 'working' if status == 'inProgress' else ('idle' if status in ('completed','failed','interrupted') else None)
            at = row['refreshed_at']
            if phase not in ('idle','working') or type(at) not in (int,float) or not math.isfinite(at):
                continue
        except (ValueError, TypeError, AttributeError):
            continue
        result[pid] = {'phase': phase, 'phase_label': 'Ocupado observado' if phase == 'working' else 'Inactivo observado',
                       'checked_at': at}
    return result
