"""GUI selection of existing destinations, using the existing Lifecycle merge.

Inventory is not authorization. A selected hash pins the complete native identity;
adding bindings requires explicit permissions and revalidation, never agent/thread
creation, replacement, removal or a separate service installer.
"""
from __future__ import annotations

from dataclasses import asdict, replace
import hashlib
from pathlib import Path
import re
import time

from .remote_bridge import Binding, LocalAdapter, canonical, require, ident, binding_dict
from .remote_lifecycle import Lifecycle
from .herdr import Herdr

ACTIONS = ('bindings_inventory', 'add_bindings')
PHASES = ('idle', 'done', 'working', 'blocked', 'unknown', 'control_channel')


class BindingsMaintenance:
    component = 'bindings'
    initial_action = 'review'

    def __init__(self, config, *, scope='user', binding_selection=None, lifecycle=None, herdr=None):
        self.base = lifecycle or Lifecycle(config, scope=scope)
        self.selection = binding_selection or []
        require(isinstance(self.selection, list), 'Selección de vínculos incompatible')
        self.herdr = herdr or Herdr(self.base.local.herdr_bin, self.base.local.herdr_socket, self.base.local.herdr_timeout_s)

    def __getattr__(self, key):
        return getattr(self.base, key)

    def inventory(self):
        self.base.refresh()
        local, cfg = self.base.local, self.base.cfg
        adapter = LocalAdapter(local, None, self.herdr, None)
        old = {b.key: b for b in cfg.bindings}
        values, diagnostics = {}, []
        try:
            observed = self.herdr.agent_list()
            require(isinstance(observed, list), 'Inventario Herdr no válido')
        except Exception:
            observed = []
            diagnostics.append('herdr_unavailable')
        names = []
        for item in observed:
            if isinstance(item, dict):
                name = item.get('name', item.get('agent'))
                if ident(name): names.append(name)
        # Ambiguous aliases are not candidates, even if their paths look right.
        names = [name for name in names if names.count(name) == 1]
        for project in local.projects.values():
            if project.mode == 'herdr':
                for agent in local.agents.values():
                    if project.id not in agent.projects: continue
                    for name in names:
                        try:
                            info = self.herdr.agent_get(name)
                            require(isinstance(info, dict) and all(ident(info.get(k)) for k in ('pane_id', 'terminal_id', 'workspace_id')))
                            existing_name = any(b.herdr_name == name and b.project_id == project.id and b.agent_id == agent.id for b in cfg.bindings)
                            # A matching path/kind only makes an option compatible.
                            # The operator must still choose this exact pairing.
                            expected_name = name == agent.herdr_name(project.id)
                            matching_path = isinstance(info.get('cwd'), str) and Path(info['cwd']).resolve() == project.path.resolve()
                            # Current official Herdr metadata uses agent for the kind.
                            # Preserve explicit legacy kinds: an alias must never override them.
                            observed_kind = info.get('kind')
                            if observed_kind is None:
                                observed_kind = info.get('agent_kind')
                            if observed_kind is None:
                                observed_kind = info.get('agent')
                            matching_kind = observed_kind == agent.kind
                            require(existing_name or expected_name or matching_path)
                            if not matching_kind:
                                diagnostics.append('agent_kind_mismatch')
                                continue
                            if info.get('cwd'): require(matching_path)
                            # The new wizard uses only metadata returned natively
                            # by Herdr. Never invoke the legacy /proc fallback.
                            native = info.get('agent_session')
                            if not isinstance(native, dict) or not ident(native.get('value')) or native.get('ambiguous'):
                                diagnostics.append('native_identity_missing')
                                continue
                            b = Binding(project.id, agent.id, native['value'], 'herdr', herdr_name=name,
                                        pane_id=info['pane_id'], terminal_id=info['terminal_id'], workspace_id=info['workspace_id'])
                            adapter.validate(b)
                            phase = info.get('agent_status') if info.get('agent_status') in PHASES else 'unknown'
                            self._candidate(values, old, b, phase, 'herdr_agent_session')
                        except Exception:
                            continue
            elif project.mode == 'control':
                for source in local.inbound_sources.values():
                    if source.project_id != project.id or not ident(source.thread_id): continue
                    try:
                        b = Binding(project.id, source.agent_id, source.thread_id, 'control', source_id=source.id)
                        adapter.validate(b)
                        self._candidate(values, old, b, 'control_channel', 'control_source')
                    except Exception:
                        continue
        # Existing configuration is not invalidated by absent/changed native
        # metadata. Keep it visible, explicitly unverified and not selectable.
        present = {x['binding'].key for x in values.values()}
        for binding in cfg.bindings:
            if binding.key not in present:
                self._candidate(values, old, binding, 'unknown', 'configured_binding')
        return values, list(dict.fromkeys(diagnostics))

    @staticmethod
    def _candidate(values, old, binding, phase, identity_source):
        existing = old.get(binding.key)
        if existing:
            # Never offer a reused key for a different physical/native identity.
            if replace(binding, operations=existing.operations, dispatch_enabled=existing.dispatch_enabled,
                       handoff_confirmed=existing.handoff_confirmed) != existing:
                return
            binding = existing
        identity = hashlib.sha256(canonical(binding_dict(binding))).hexdigest()
        values[identity] = {'binding': binding, 'candidate': {'candidate_id': identity,
            **{k: getattr(binding, k) for k in ('project_id', 'agent_id', 'thread_id', 'backend', 'herdr_name')},
            'phase': phase, 'existing': existing is not None, 'identity_source': identity_source}}

    def selected(self):
        values, _ = self.inventory()
        require(self.selection, 'Selecciona al menos un destino observado')
        additions, seen = [], set()
        for item in self.selection:
            require(isinstance(item, dict) and set(item) == {'candidate_id', 'dispatch_enabled', 'handoff_confirmed'}, 'Selección incompatible')
            key = item['candidate_id']
            require(isinstance(key, str) and re.fullmatch(r'[0-9a-f]{64}', key) and key in values and key not in seen,
                    'El destino observado cambió o la selección no es única; consulta el inventario de nuevo')
            seen.add(key)
            require(type(item['dispatch_enabled']) is bool and type(item['handoff_confirmed']) is bool)
            require(not item['dispatch_enabled'] or item['handoff_confirmed'], 'Sin relevo explícito sólo se permite observación')
            value = values[key]
            require(not value['candidate']['existing'], 'El vínculo ya existe; no se sustituyen identidades ni permisos')
            b = replace(value['binding'], dispatch_enabled=item['dispatch_enabled'], handoff_confirmed=item['handoff_confirmed'],
                        operations=('dispatch', 'status', 'results') if item['dispatch_enabled'] else ('status', 'results'))
            additions.append(asdict(b))
        # Existing merge performs duplicate physical target, permission and scope checks.
        import json
        return json.loads(canonical(additions))

    def _read_plan(self, action, release, expected_sha):
        release = self.base.ledger['release']['path'] if self.base.ledger and self.base.ledger.get('phase') == 'installed' else release
        candidate = self.base.release_info(release)
        require(expected_sha is None or expected_sha == candidate['sha'], 'La release del puente cambió')
        return {'action': action, 'component': self.component, 'machine_id': self.cfg.machine_id,
                'authority_id': self.cfg.authority_id, 'scope': self.scope, 'unit': str(self.unit), 'release': candidate,
                'bindings': [b.public() for b in self.cfg.bindings], 'dry_run': True, 'applied': False, 'verified': False,
                'network_changes': False, 'credential_creation': False, 'dependency_installs': False,
                'preserves': ['Todos los vínculos, permisos, servicios, agentes, hilos y datos existentes'],
                'changes': ['Observar destinos existentes; no autorizar ni modificar configuración'], 'pending_action': None}

    def plan(self, action, release=None, expected_sha=None, **kwargs):
        require(action in (*ACTIONS, 'review'), 'Acción de vínculos no permitida')
        if action == 'bindings_inventory':
            values, diagnostics = self.inventory()
            plan = self._read_plan(action, release, expected_sha)
            plan['binding_inventory'] = {'observed_at': time.time(), 'candidates': [x['candidate'] for x in values.values()], 'diagnostics': diagnostics}
            plan['plan_token'] = hashlib.sha256(canonical(plan)).hexdigest()
            return plan
        if action == 'review' and not self.base.ledger:
            plan = self._read_plan(action, release, expected_sha)
            plan['plan_token'] = hashlib.sha256(canonical(plan)).hexdigest()
            return plan
        additions = self.selected() if action == 'add_bindings' else None
        local_action = ('update' if self.base.ledger and self.base.ledger['phase'] == 'installed' else 'install') if action == 'add_bindings' else 'review'
        release = self.base.ledger['release']['path'] if action == 'add_bindings' and self.base.ledger and self.base.ledger.get('phase') == 'installed' else release
        local_plan = self.base.plan(local_action, release=release, expected_sha=expected_sha, add_bindings=additions)
        self._local_plan, self._additions = local_plan, additions
        plan = {**local_plan, 'action': action, 'component': self.component, 'underlying_action': local_action,
                'pending_action': 'add_bindings' if local_plan.get('pending_action') and self.base.ledger.get('configuration') else local_plan.get('pending_action')}
        plan['plan_token'] = hashlib.sha256(canonical({'local_plan': local_plan['plan_token'], 'selection': self.selection if action == 'add_bindings' else []})).hexdigest()
        return plan

    def execute(self, action, *, release=None, expected_sha=None, expected_plan=None, apply=False, **kwargs):
        require(action != 'bindings_inventory' or not apply, 'El inventario es sólo lectura y no admite aplicar')
        plan = self.plan(action, release, expected_sha)
        if not apply: return plan
        require(plan['plan_token'] == expected_plan, 'La identidad o el plan de vínculos cambió')
        if action == 'review' and not self.base.ledger:
            return {**plan, 'dry_run': False, 'applied': False, 'verified': True}
        local = self.base.execute(plan['underlying_action'], release=plan['release']['path'], expected_sha=expected_sha,
                                  expected_plan=self._local_plan['plan_token'], apply=True, add_bindings=self._additions)
        return {**local, 'action': action, 'component': self.component, 'plan_token': plan['plan_token'],
                'underlying_action': plan['underlying_action'], 'pending_action': plan.get('pending_action')}
