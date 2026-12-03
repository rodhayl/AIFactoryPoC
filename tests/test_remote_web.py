"""Remote-machine UI against an inert service. No SSH, network, agents or installers."""
from copy import deepcopy
from html.parser import HTMLParser
import re

import pytest
from starlette.testclient import TestClient

from orchestrator.remote_machines import RemoteMachineError
from orchestrator.web import create_app
from test_orchestrator import env  # noqa: F401
from test_workspace import HDR, InertDispatcher


class Forms(HTMLParser):
    def __init__(self, html):
        super().__init__(); self.forms = []; self.current = None; self.feed(html)
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form':
            self.current = {'action': attrs.get('action'), 'fields': {}, 'disabled': []}; self.forms.append(self.current)
        if self.current is not None and tag in {'input', 'button'}:
            if attrs.get('name') and attrs.get('type') == 'hidden':
                self.current['fields'][attrs['name']] = attrs.get('value', '')
            if 'disabled' in attrs: self.current['disabled'].append(attrs)
    def handle_endtag(self, tag):
        if tag == 'form': self.current = None


def fields(response, suffix):
    return next(f['fields'] for f in Forms(response.text).forms if f['action'].endswith(suffix)
                or suffix == '/jobs' and f['action'].endswith('/jobs/preview'))


class SimulatedMachines:
    def __init__(self):
        self.rows = {}; self.jobs = {}; self.schedules = {}; self.enqueues = []; self.calls = []; self.keys = {}; self.fail = None
    def bind_queue(self, db, wake):
        self.db, self.wake = db, wake
    def enqueue(self, mid, payload, request_key, by):
        self.enqueues.append((mid, deepcopy(payload), request_key, by))
        return self.dispatch(mid, payload, request_key, by)
    def list_schedules(self, mid):
        return deepcopy([s for s in self.schedules.values() if s["machine_id"] == mid])
    def schedule(self, mid, payload, spec, activate, request_key, by):
        if request_key in self.keys: return deepcopy(self.schedules[self.keys[request_key]])
        sid = "s" + str(len(self.schedules) + 1)
        item = {"id": sid, "machine_id": mid, "task_id": "task-"+sid, "state": "active" if activate else "paused", "revision": 1,
                "title": payload["title"], "spec_json": spec.to_json(), "next_fire_utc": spec.start_utc if activate else None}
        self.schedules[sid] = item; self.keys[request_key] = sid; self.calls.append(("schedule", mid, deepcopy(payload), spec, activate))
        return deepcopy(item)
    def schedule_action(self, mid, sid, action, revision, by):
        item = self.schedules[sid]
        if item["machine_id"] != mid: raise RemoteMachineError("not_found", "No existe la programación")
        if revision != item["revision"]: raise RemoteMachineError("revision_conflict", "La programación cambió")
        self.calls.append(("schedule_action", mid, sid, action)); item["revision"] += 1
        item["state"] = "paused" if action == "pause" else "active"
        return deepcopy(item)
    def list_machines(self): return deepcopy(list(self.rows.values()))
    def get_machine(self, mid):
        if mid not in self.rows: raise RemoteMachineError('not_found', 'No existe esta máquina.')
        return deepcopy(self.rows[mid])
    def register(self, payload, request_key, by):
        if request_key in self.keys: return self.get_machine(self.keys[request_key])
        if payload['id'] in self.rows: raise RemoteMachineError('conflict', 'El identificador ya existe.')
        item = {**deepcopy(payload), 'status': 'unpaired', 'revision': 1, 'capabilities': {},
                'observed_at': None, 'last_error': '', 'history': [], 'enrollment': {
                    'manual_command': 'python -m orchestrator.remote_bridge enroll --machine-id ' + payload['id'],
                    'ssh_command': 'ssh -- ' + payload['address'] + ' <local enrolment command>',
                    'notes': 'No se crean permisos ni se arranca el servicio.'}}
        self.rows[item['id']] = item; self.keys[request_key] = item['id']
        self.calls.append(('register', deepcopy(payload), request_key, by)); return deepcopy(item)
    def _change(self, mid, revision, key, action):
        if key in self.keys: return self.rows[mid], True
        item = self.rows[mid]
        if revision != item['revision']: raise RemoteMachineError('stale', 'La revisión cambió. Recarga la ficha.')
        if self.fail: raise self.fail
        self.keys[key] = mid; self.calls.append((action, mid)); item['revision'] += 1
        return item, False
    def verify(self, mid, revision, by, request_key=''):
        item, duplicate = self._change(mid, revision, request_key, 'verify')
        if not duplicate:
            item.update(status='probed', observed_at=1700000000, capabilities={
                'demo': {'protocol': 'simulated-1', 'projects': [{'project_id': 'demo', 'agents': [
                    {'agent_id': 'a1', 'thread_id': 'thread-a1', 'backend': 'simulated', 'operations': ['dispatch'], 'dispatch_enabled': True},
                    {'agent_id': 'a2', 'thread_id': 'thread-a2', 'backend': 'simulated', 'operations': ['status'], 'dispatch_enabled': False}]}],
                    'api_key': 'not-for-ui'}})
        return deepcopy(item)
    def configure(self, mid, scope, revision, by, request_key=''):
        item, duplicate = self._change(mid, revision, request_key, 'configure')
        if not duplicate: item.update(deepcopy(scope))
        return deepcopy(item)
    def action(self, mid, action, revision, request_key, by):
        item, duplicate = self._change(mid, revision, request_key, action)
        if not duplicate:
            status = {'activate': 'ready', 'pause': 'paused', 'resume': 'ready', 'disable': 'disabled'}.get(action)
            if status: item['status'] = status
            item['history'].append({'action': action, 'at': 1700000001, 'status': 'plan_only' if action.startswith('prepare_') else status,
                                    'message': 'Plan pendiente; evidencias conservadas.'})
        return deepcopy(item)

    def list_jobs(self, mid, *, warnings=None):
        return deepcopy([j for j in self.jobs.values() if j["machine_id"] == mid])
    def dispatch(self, mid, payload, request_key, by):
        if request_key in self.keys:
            return deepcopy(self.jobs[self.keys[request_key]])
        if self.rows[mid]["status"] != "ready":
            raise RemoteMachineError("paused", "La máquina no está habilitada")
        jid = "job-" + str(len(self.jobs) + 1)
        self.jobs[jid] = {"id": jid, "machine_id": mid, "title": payload["title"], "status": "sent",
                          "identity": {**{k: payload[k] for k in ("project_id", "agent_id", "thread_id")}, "machine_id": mid},
                          "updated_at": 1700000000, "closure": None, "last_error": "", "payload": deepcopy(payload)}
        self.keys[request_key] = jid
        self.calls.append(("dispatch", mid, deepcopy(payload)))
        return deepcopy(self.jobs[jid])
    def refresh_job(self, mid, jid, by):
        j = self.jobs[jid]
        if j["machine_id"] != mid: raise RemoteMachineError("not_found", "Encargo no encontrado")
        self.calls.append(("refresh", mid, jid))
        j["status"] = "succeeded"
        j["closure"] = {"revision": 7, "technical_status": "succeeded", "control_state": None,
                        "integrity": True, "can_accept": True, "dependency_satisfied": False,
                        "acceptance": "NOT_REVIEWED", "receipt_sha256": "f" * 64,
                        "receipt": {"summary": "Simulated result", "evidence": [{"kind": "tests", "id": "tests-1", "sha256": "a" * 64, "content": "Synthetic evidence"}]},
                        "advice": []}
        return deepcopy(j)
    def accept_job(self, mid, jid, revision, by, evidence):
        j = self.jobs[jid]; closure = j["closure"]
        if j["machine_id"] != mid: raise RemoteMachineError("not_found", "Encargo no encontrado")
        if revision != closure["revision"]: raise RemoteMachineError("revision_conflict", "El recibo cambió. Revisa la evidencia actual.")
        if not closure["can_accept"] or not closure["integrity"]: raise RemoteMachineError("invalid", "No se puede aceptar")
        self.calls.append(("accept", mid, jid, revision, by, evidence))
        closure.update(revision=revision+1, acceptance="ACCEPTED", dependency_satisfied=True,
                       accepted_by=by, acceptance_note=evidence, accepted_at=1700000001)
        return deepcopy(closure)


@pytest.fixture
def ui(env):
    manager = SimulatedMachines(); dispatch = InertDispatcher()
    # Central maintenance uses the manager's durable store even when disabled.
    # Keep this inert UI double faithful to that existing constructor contract.
    from orchestrator.remote_machines import RemoteMachineStore
    manager.store = RemoteMachineStore(env.cfg.data_dir / 'inert-remote-machines.sqlite')
    manager.cfg = env.cfg
    app = create_app(env.cfg, env.db, dispatch, env.herdr, b'q' * 32, remotes=manager)
    client = TestClient(app, client=('127.0.0.1', 5000))
    return client, manager, dispatch


def add(ui, **extra):
    c, _, _ = ui
    data = {**fields(c.get('/machines', headers=HDR), '/machines'), 'id': 'linux',
            'label': 'Linux de trabajo', 'address': 'linux.tailtest.ts.net', 'port': '9444', 'projects': ['demo'], **extra}
    response = c.post('/machines', data=data, headers=HDR, follow_redirects=False)
    return response, data


def test_get_and_cancel_are_read_only_and_never_connect(ui):
    c, manager, dispatch = ui
    r = c.get('/machines', headers=HDR)
    assert r.status_code == 200 and 'Guardar alta sin conectar' in r.text
    assert 'No introduzcas contraseñas ni claves' in r.text
    assert manager.calls == [] and not dispatch.wakes and not dispatch.launches
    assert 'href="/machines">Cancelar y descartar' in r.text
    assert r.headers['cache-control'] == 'no-store'


def test_registration_preserves_endpoint_and_default_no_permissions(ui):
    r, _ = add(ui)
    assert r.status_code == 303 and r.headers['location'] == '/machines/linux'
    c, manager, dispatch = ui
    assert manager.rows['linux']['projects'] == ['demo'] and manager.rows['linux']['agents'] == {'demo': []}
    assert manager.rows['linux']['status'] == 'unpaired'
    assert manager.calls[0][1]['port'] == 9444
    detail = c.get('/machines/linux', headers=HDR)
    assert 'Sin enlazar' in detail.text and 'No hay capacidades verificadas' in detail.text
    assert 'data-enrollment-command' in detail.text and 'data-ssh-command' in detail.text
    assert 'No se ignoran certificados TLS' in detail.text
    assert manager.calls == [manager.calls[0]] and not dispatch.launches


def test_register_double_click_deduplicates_same_key(ui):
    r, data = add(ui)
    c, manager, _ = ui
    assert c.post('/machines', data=data, headers=HDR, follow_redirects=False).status_code == 303
    assert len(manager.calls) == 1 and len(manager.rows) == 1


@pytest.mark.parametrize('extra', [
    {'id': '../x'}, {'id': 'linux;shutdown'}, {'port': '65536'}, {'port': '0'},
    {'projects': ['unknown']}, {'remote_project_ids': '../evil'}, {'remote_project_ids': 'project;command'}, {'projects': [], 'agents__demo': ['a1']},
    {'projects': ['demo'], 'agents__demo': ['unknown']}, {'projects': ['other'], 'agents__other': ['a2']},
    {'projects': ['demo'], 'agents__unknown': ['a1']},
])
def test_invalid_registration_keeps_draft_without_any_service_action(ui, extra):
    r, _ = add(ui, **extra)
    assert r.status_code == 400 and 'No se guardó el alta' in r.text
    assert 'Linux de trabajo' in r.text and 'linux.tailtest.ts.net' in r.text
    assert ui[1].calls == []


def test_csrf_and_origin_and_identity_guard_before_mutation(ui):
    c, manager, _ = ui
    r, data = add(ui)
    before = deepcopy(manager.calls)
    for headers, payload in [(HDR, {**data, 'csrf': 'bad'}),
                             ({**HDR, 'origin': 'https://evil.invalid'}, data),
                             ({**HDR, 'tailscale-user-login': 'other@example.com'}, data)]:
        assert c.post('/machines', data=payload, headers=headers).status_code == 403
    assert manager.calls == before
    assert c.get('/machines', headers={'host': HDR['host']}).status_code == 403


def test_explicit_verify_repeated_then_reload_never_recontacts(ui):
    add(ui); c, manager, _ = ui
    page = c.get('/machines/linux', headers=HDR)
    data = fields(page, '/verify')
    r = c.post('/machines/linux/verify', data=data, headers=HDR, follow_redirects=False)
    assert r.status_code == 303 and [x[0] for x in manager.calls] == ['register', 'verify']
    assert c.post('/machines/linux/verify', data=data, headers=HDR, follow_redirects=False).status_code == 303
    updated = c.get('/machines/linux', headers=HDR)
    assert 'simulated-1' in updated.text and 'not-for-ui' not in updated.text
    assert 'Capacidades consultadas' in updated.text and 'No hay capacidades verificadas' not in updated.text
    assert 'value="activate"' in updated.text
    assert [x[0] for x in manager.calls] == ['register', 'verify']


def test_explicit_scope_and_stale_tab_preserve_original_revision(ui):
    add(ui); c, manager, _ = ui
    page = c.get('/machines/linux', headers=HDR)
    c.post('/machines/linux/verify', data=fields(page, '/verify'), headers=HDR)
    page = c.get('/machines/linux', headers=HDR)
    data = {**fields(page, '/scope'), 'projects': ['demo'], 'agents__demo': ['a1']}
    assert c.post('/machines/linux/scope', data=data, headers=HDR, follow_redirects=False).status_code == 303
    assert manager.rows['linux']['agents'] == {'demo': ['a1']}
    # New request from an old tab cannot silently change the scopes.
    data['request_key'] = 'stale_request_key_123456'
    data['agents__demo'] = ['a2']
    response = c.post('/machines/linux/scope', data=data, headers=HDR)
    assert response.status_code == 409
    assert fields(response, '/scope')['revision'] == data['revision']
    assert 'name="agents__demo" value="a2" checked' in response.text
    assert manager.rows['linux']['agents'] == {'demo': ['a1']}
    assert 'Recargar la ficha y descartar' in response.text


def test_failure_is_actionable_and_does_not_present_connected_state(ui):
    add(ui); c, manager, _ = ui
    manager.fail = RemoteMachineError('timeout', 'No respondió el puente. Comprueba el servicio local y el destino Tailscale.')
    page = c.get('/machines/linux', headers=HDR)
    response = c.post('/machines/linux/verify', data=fields(page, '/verify'), headers=HDR)
    assert response.status_code == 503 and 'No respondió el puente' in response.text
    assert 'Sin enlazar' in response.text and manager.rows['linux']['status'] == 'unpaired'
    assert len(manager.calls) == 1


@pytest.mark.parametrize('action', ['prepare_update', 'prepare_rollback', 'prepare_uninstall'])
def test_maintenance_requires_explicit_plan_confirmation_preserves_evidence(ui, action):
    add(ui); c, manager, _ = ui
    page = c.get('/machines/linux', headers=HDR)
    form = next(f['fields'] for f in Forms(page.text).forms if f['action'].endswith('/action') and 'action' not in f['fields'])
    data = {**form, 'action': action}
    assert c.post('/machines/linux/action', data=data, headers=HDR).status_code == 400
    assert len(manager.calls) == 1
    response = c.post('/machines/linux/action', data={**data, 'confirm_plan': 'yes'}, headers=HDR)
    assert response.status_code == 200 and 'Plan pendiente; evidencias conservadas' in response.text
    assert manager.rows['linux']['status'] == 'unpaired'
    assert manager.rows['linux']['history'][0]['status'] == 'plan_only'
    assert 'no es una instalación, ejecución ni aceptación demostrada' in response.text


def test_forged_action_and_malformed_revision_are_not_forwarded(ui):
    add(ui); c, manager, _ = ui
    form = fields(c.get('/machines/linux', headers=HDR), '/action')
    for payload in ({**form, 'action': 'shell'}, {**form, 'revision': '-1'}, {**form, 'request_key': 'x'}):
        assert c.post('/machines/linux/action', data=payload, headers=HDR).status_code == 400
    assert len(manager.calls) == 1


def test_unknown_machine_recovers_to_inventory(ui):
    r = ui[0].get('/machines/missing', headers=HDR)
    assert r.status_code == 404 and 'Volver a máquinas' in r.text


def test_all_server_content_is_escaped_and_no_shell_form(ui):
    add(ui); c, manager, _ = ui
    injected = '<script>alert("bad")</script>'
    manager.rows['linux']['label'] = injected
    manager.rows['linux']['last_error'] = injected
    manager.rows['linux']['enrollment']['manual_command'] = injected
    response = c.get('/machines/linux', headers=HDR)
    assert injected not in response.text and '&lt;script&gt;' in response.text
    assert 'name="password"' not in response.text and 'name="command"' not in response.text
    assert 'name="token"' not in response.text and 'name="private_key"' not in response.text
    assert 'data-draft' not in response.text  # enrolment commands never copied into browser draft storage


def ready(ui):
    add(ui, agents__demo=["a1"])
    c, manager, _ = ui
    page = c.get("/machines/linux", headers=HDR)
    c.post("/machines/linux/verify", data=fields(page, "/verify"), headers=HDR)
    page = c.get("/machines/linux", headers=HDR)
    activate = next(f["fields"] for f in Forms(page.text).forms if f["fields"].get("action") == "activate")
    c.post("/machines/linux/action", data=activate, headers=HDR)
    return c.get("/machines/linux/jobs", headers=HDR)


def send(ui, **extra):
    c, _, _ = ui
    page = c.get("/machines/linux/jobs", headers=HDR)
    data = {**fields(page, "/jobs"), "target": "demo|a1|thread-a1", "title": "Encargo simulado", "instructions": "Hacer pruebas sintéticas",
            "criteria": "Resultado retenido\nPruebas verificables", "confirm_send": "yes", **extra}
    return c.post("/machines/linux/jobs", data=data, headers=HDR, follow_redirects=False), data


def test_jobs_get_is_readonly_exact_target_and_no_new_session(ui):
    page = ready(ui); c, manager, dispatch = ui
    before = deepcopy(manager.calls)
    assert page.status_code == 200 and 'value="demo|a1|thread-a1"' in page.text
    assert 'value="demo|a2|thread-a2"' not in page.text and 'name="thread_id"' not in page.text
    assert "No se crean hilos alternativos" in page.text and "Sin encargos remotos" in page.text
    c.get("/machines/linux/jobs", headers=HDR)
    assert manager.calls == before and not dispatch.wakes and not dispatch.launches


def test_dispatch_explicit_dedup_and_technical_not_acceptance(ui):
    ready(ui); c, manager, _ = ui
    response, data = send(ui)
    assert response.status_code == 303
    c.post("/machines/linux/jobs", data=data, headers=HDR)
    assert len([x for x in manager.calls if x[0] == "dispatch"]) == 1
    payload = manager.jobs["job-1"]["payload"]
    assert payload["thread_id"] == "thread-a1" and payload["criteria"] == ["Resultado retenido", "Pruebas verificables"]
    page = c.get("/machines/linux/jobs", headers=HDR)
    assert "Llamada enviada; ejecución no acreditada" in page.text
    assert "No hay un recibo de cierre verificado" in page.text
    assert '/jobs/job-1/accept' not in page.text


@pytest.mark.parametrize("extra", [{"confirm_send": ""}, {"target": "demo|a2|thread-a2"},
                                    {"target": "other|a1|thread-a1"}, {"target": "demo|a1|unrelated-thread"},
                                    {"dependencies": ["forged"]}])
def test_forged_or_unconfirmed_dispatch_rejected_and_draft_retained(ui, extra):
    ready(ui); response, data = send(ui, **extra)
    assert response.status_code == 400 and "Hacer pruebas sintéticas" in response.text
    assert fields(response, "/jobs")["request_key"] == data["request_key"]
    assert not ui[1].jobs


def test_refresh_no_redispatch_and_accept_requires_human_evidence(ui):
    ready(ui); send(ui); c, manager, _ = ui
    page = c.get("/machines/linux/jobs", headers=HDR)
    response = c.post("/machines/linux/jobs/job-1/refresh", data=fields(page, "/refresh"), headers=HDR)
    assert response.status_code == 200 and "Éxito técnico" in response.text and "Pendiente de aceptación" in response.text
    assert "Synthetic evidence" in response.text
    assert len([x for x in manager.calls if x[0] == "dispatch"]) == 1
    accept = fields(response, "/accept")
    assert accept["revision"] == "7"
    assert c.post("/machines/linux/jobs/job-1/accept", data=accept, headers=HDR).status_code == 400
    accepted = c.post("/machines/linux/jobs/job-1/accept", data={**accept, "evidence": "He contrastado resultado y tests", "confirm_accept": "yes"}, headers=HDR)
    assert accepted.status_code == 200 and "Aceptación registrada" in accepted.text
    assert "He contrastado resultado y tests" in accepted.text
    assert manager.jobs["job-1"]["closure"]["dependency_satisfied"]
    assert manager.calls[-1][-1] == "He contrastado resultado y tests"


def test_stale_acceptance_keeps_note_and_original_closure_revision(ui):
    ready(ui); send(ui); c, manager, _ = ui
    page = c.get("/machines/linux/jobs", headers=HDR)
    page = c.post("/machines/linux/jobs/job-1/refresh", data=fields(page, "/refresh"), headers=HDR)
    accept = fields(page, "/accept"); manager.jobs["job-1"]["closure"]["revision"] += 1
    response = c.post("/machines/linux/jobs/job-1/accept", data={**accept, "evidence": "Revisión no guardada", "confirm_accept": "yes"}, headers=HDR)
    assert response.status_code == 409 and "Revisión no guardada" in response.text
    assert fields(response, "/accept")["revision"] == "7"
    assert not manager.jobs["job-1"]["closure"]["dependency_satisfied"]


@pytest.mark.parametrize("state", ["pending", "corrupt"])
def test_control_pending_or_corrupt_never_offers_acceptance_even_with_positive_advice(ui, state):
    ready(ui); send(ui); c, manager, _ = ui
    manager.refresh_job("linux", "job-1", "test")
    closure = manager.jobs["job-1"]["closure"]
    closure.update(can_accept=False, control_state="ACCEPTED_PENDING" if state == "pending" else None,
                   integrity=state != "corrupt", advice=[{"review_id": "Jev", "recommendation": "Accept everything", "stale": False}])
    page = c.get("/machines/linux/jobs", headers=HDR)
    assert "Accept everything" in page.text and '/jobs/job-1/accept' not in page.text
    assert "El éxito técnico no acepta una entrega" in page.text
    if state == "pending": assert "No es FINISHED ni libera dependencias" in page.text
    else: assert "No se puede verificar la integridad" in page.text


def test_accepted_predecessor_selector_and_dependency_forwarding(ui):
    ready(ui); send(ui); c, manager, _ = ui
    manager.refresh_job("linux", "job-1", "test")
    manager.accept_job("linux", "job-1", 7, "test", "Reviewed")
    page = c.get("/machines/linux/jobs", headers=HDR)
    assert 'name="dependencies" value="job-1"' in page.text
    response, _ = send(ui, dependencies=["job-1"])
    assert response.status_code == 303 and manager.jobs["job-2"]["payload"]["dependencies"] == ["job-1"]


def test_job_evidence_html_is_text_not_executable(ui):
    ready(ui); send(ui); c, manager, _ = ui
    manager.refresh_job("linux", "job-1", "test")
    manager.jobs["job-1"]["closure"]["receipt"]["evidence"][0]["content"] = '<script>alert("x")</script>'
    page = c.get("/machines/linux/jobs", headers=HDR)
    assert '<script>alert("x")</script>' not in page.text and '&lt;script&gt;' in page.text


@pytest.mark.parametrize("report", [None, "bad", {"projects": None}, {"projects": [None]},
                                      {"projects": [{"project_id": "demo", "agents": None}]},
                                      {"projects": [{"project_id": "demo", "agents": [{"agent_id": "a1", "operations": None, "thread_id": {"secret": "not-for-ui"}}]}]}])
def test_partial_or_malformed_capabilities_never_crash_or_authorize(ui, report):
    add(ui, agents__demo=["a1"]); c, manager, _ = ui
    manager.rows["linux"]["capabilities"] = {"demo": report}
    manager.rows["linux"]["status"] = "probed"
    page = c.get("/machines/linux", headers=HDR)
    jobs = c.get("/machines/linux/jobs", headers=HDR)
    assert page.status_code == jobs.status_code == 200
    assert "not-for-ui" not in page.text and 'value="demo|a1|' not in jobs.text
