"""Passive availability against inert transports and the real bridge preflight.

These fixtures never contact a machine or send a native prompt. Observed idle is
not a dispatch authorization and the displayed state is not a readiness latch.
"""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from orchestrator import remote_bridge as rb
from orchestrator.remote_availability import presentation
from orchestrator.remote_machines import RemoteMachineError, RemoteMachineManager, SCHEMA
from orchestrator.web import create_app
from test_orchestrator import env  # noqa: F401
from test_remote_bridge import local, setup  # noqa: F401
from test_remote_web import fields
from test_workspace import HDR, InertDispatcher


class DiscoveryBridge:
    def __init__(self):
        self.calls = []
        self.failure = None
        self.wrong_envelope = False
        self.rows = None
        self.phase = "idle"
        self.backend = "herdr"

    def call(self, machine, request, secret):
        self.calls.append(deepcopy(request))
        project = request["project_id"]
        binding = {"project_id": project, "agent_id": "worker", "thread_id": "thread-existing",
                   "backend": self.backend, "dispatch_enabled": True, "operations": ["dispatch", "status", "results"]}
        if request["operation"] == "capabilities":
            result = {"protocol": SCHEMA, "projects": [{"project_id": project, "agents": [binding]}]}
        elif request["operation"] == "discover_agents":
            if self.failure:
                raise self.failure
            result = {"agents": deepcopy(self.rows) if self.rows is not None else [
                {**binding, "observed": True, "phase": self.phase, "technical_status": "unknown"}],
                "acceptance": "NOT_INFERRED", "secret": "never-retain-this"}
        else:
            raise AssertionError("Passive test reached a non-discovery operation")
        return {**request, "project_id": "other" if self.wrong_envelope else project, "status": "OK", "result": result}


def manager_for(cfg, transport=None):
    manager = RemoteMachineManager(cfg, transport=transport or DiscoveryBridge(),
                                   secret_provider=lambda _: b"synthetic-key-not-real-0000000000000", clock=lambda: 1000)
    manager.register({"id": "machine", "address": "machine.tailtest.ts.net", "projects": ["demo"],
                      "agents": {"demo": ["worker"]}}, "register-machine-0001", "owner")
    manager.verify("machine", 1, "owner", "verify-machine-00001")
    return manager


@pytest.fixture
def central(tmp_path):
    return manager_for(SimpleNamespace(data_dir=tmp_path, public_origin="https://central.tailtest.ts.net"))


def observe(manager, key="observe-machine-0001"):
    return manager.discover_agents("machine", manager.get_machine("machine")["revision"], "owner", key)


def row(machine):
    return machine["availability"]["demo"]["agents"][0]


@pytest.mark.parametrize("phase", ["idle", "done", "working", "blocked", "unknown", "runtime_future_phase"])
def test_scoped_dated_state_not_availability_gate(central, phase):
    central.transport.phase = phase
    old = central.get_machine("machine")
    m = observe(central)
    assert row(m)["phase"] == (phase if phase != "runtime_future_phase" else "unknown")
    assert row(m)["identity"] == "matched"
    assert m["availability"]["demo"]["checked_at"] == 1000
    assert m["status"] == old["status"] == "probed"
    assert m["agents"] == old["agents"] and m["capabilities"] == old["capabilities"]
    assert central.list_jobs("machine") == []
    assert [x["operation"] for x in central.transport.calls] == ["capabilities", "discover_agents"]
    assert central.transport.calls[-1]["agent_id"] == central.transport.calls[-1]["thread_id"] == ""
    assert central.transport.calls[-1]["payload"] == {}
    assert "never-retain-this" not in json.dumps(m)


@pytest.mark.parametrize("kind,identity,diagnostic", [
    ("absent", "unknown", "missing"), ("native_changed", "unverified", "unverified"),
    ("binding_changed", "mismatch", "mismatch"), ("duplicate", "unknown", "ambiguous"),
    ("wrong_backend", "mismatch", "mismatch"),
])
def test_absent_mismatch_unverified_and_ambiguous_never_idle(central, kind, identity, diagnostic):
    good = {**row(observe(central)), "observed": True, "phase": "idle"}
    if kind == "absent": rows = []
    elif kind == "native_changed": rows = [{**good, "observed": False}]
    elif kind == "binding_changed": rows = [{**good, "thread_id": "other-thread"}]
    elif kind == "wrong_backend": rows = [{**good, "backend": "control"}]
    else: rows = [good, good]
    central.transport.rows = rows
    result = observe(central, "observe-machine-0002")
    assert row(result)["identity"] == identity and row(result)["diagnostic"] == diagnostic
    assert row(result)["phase"] == "unknown"


@pytest.mark.parametrize("failure", [RemoteMachineError("transport", "password=SECRET"),
    RuntimeError("Authorization: Bearer SECRET"), OSError("secret transport detail"),
    RemoteMachineError("protocol", "unsafe protocol detail"), RemoteMachineError("identity", "unsafe identity detail")])
def test_failed_query_replaces_previous_idle_sanitized_and_preserves_authorization(central, failure):
    m = observe(central)
    m = central.action("machine", "activate", m["revision"], "activate-machine-001", "owner")
    central.transport.failure = failure
    central.clock = lambda: 2000
    m = observe(central, "observe-machine-0002")
    assert row(m)["phase"] == "unknown" and row(m)["identity"] == "unknown"
    assert m["availability"]["demo"]["checked_at"] == 2000
    assert m["status"] == "ready"  # no hidden enable/disable or readiness gate
    serialized = json.dumps(m) + central.store.path.read_bytes().decode("latin-1")
    for secret in ("SECRET", "unsafe protocol detail", "unsafe identity detail", "secret transport detail", "never-retain-this"):
        assert secret not in serialized


@pytest.mark.parametrize("values", [None, {}, [None], [{"project_id": "other", "phase": "idle"}]])
def test_malformed_or_wrong_scope_list_is_unknown(central, values):
    central.transport.rows = values if values is not None else {"secret": "malformed"}
    m = observe(central)
    assert m["availability"]["demo"]["diagnostic"] == "protocol"
    assert row(m)["phase"] == "unknown"


def test_wrong_envelope_is_unknown_not_old_success(central):
    observe(central)
    central.transport.wrong_envelope = True
    m = observe(central, "observe-machine-0002")
    assert m["availability"]["demo"]["diagnostic"] == "identity"
    assert row(m)["phase"] == "unknown"


def test_only_allowlisted_remote_fields_are_persisted(central):
    central.transport.rows = [{"project_id": "demo", "agent_id": "worker", "thread_id": "thread-existing", "backend": "herdr",
                               "observed": True, "phase": "SECRET_PHASE", "technical_status": "SECRET_STATUS",
                               "token": "SECRET_TOKEN", "details": {"secret": "SECRET_DETAIL"}}]
    m = observe(central)
    assert row(m)["identity"] == "matched" and row(m)["phase"] == "unknown"
    assert "SECRET_" not in json.dumps(m)
    assert row(m)["diagnostic"] == "unknown_phase"


def test_control_channel_observed_does_not_mean_native_identity_or_idle(central):
    central.transport.backend = "control"
    central.verify("machine", 2, "owner", "verify-machine-00002")
    m = observe(central)
    assert row(m)["identity"] == "channel_only" and row(m)["phase"] == "control_channel"


def test_repeated_and_concurrent_requests_read_once_stale_revision_no_io(central):
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: central.discover_agents("machine", 2, "owner", "observe-machine-0001"), range(4)))
    assert all(x["availability"]["demo"]["diagnostic"] in ("", "incomplete") for x in results)
    assert row(central.get_machine("machine"))["phase"] == "idle"
    assert len(central.transport.calls) == 2
    with pytest.raises(RemoteMachineError, match="cambió"):
        central.discover_agents("machine", 2, "owner", "observe-machine-0002")
    assert len(central.transport.calls) == 2
    central.transport.phase = "working"
    newer = observe(central, "observe-machine-0003")
    central.discover_agents("machine", 2, "owner", "observe-machine-0001")
    assert central.get_machine("machine") == newer
    before = len(central.transport.calls)
    central.get_machine("machine"); central.list_machines(); presentation(newer)
    assert len(central.transport.calls) == before


def test_query_requires_capability_baseline_and_scope_change_invalidates(central):
    observe(central)
    m = central.get_machine("machine")
    central.configure("machine", {"projects": ["demo"], "agents": {"demo": []}}, m["revision"], "owner", "scope-machine-00001")
    assert central.get_machine("machine")["availability"] == {}
    before = len(central.transport.calls)
    with pytest.raises(RemoteMachineError, match="Verifica primero"):
        observe(central, "observe-machine-0002")
    assert len(central.transport.calls) == before
    m = central.verify("machine", central.get_machine("machine")["revision"], "owner", "verify-machine-00002")
    assert m["availability"] == {}
    m = observe(central, "observe-machine-0003")
    assert not presentation(m)[0]["agents"][0]["authorized"]
    assert m["agents"] == {"demo": []}


def test_one_failed_project_does_not_hide_another(central):
    m = central.get_machine("machine")
    m = central.configure("machine", {"projects": ["demo", "second"], "agents": {"demo": ["worker"], "second": ["worker"]}},
                          m["revision"], "owner", "scope-machine-00001")
    central.verify("machine", m["revision"], "owner", "verify-machine-00002")
    original = central.transport.call
    def call(machine, request, secret):
        if request["project_id"] == "demo": raise RuntimeError("secret error")
        return original(machine, request, secret)
    central.transport.call = call
    m = observe(central)
    assert m["availability"]["demo"]["diagnostic"] == "read_failed"
    assert m["availability"]["second"]["agents"][0]["phase"] == "idle"


def test_explicit_web_action_get_back_reload_replay_and_csrf_are_passive(env):
    manager = manager_for(env.cfg)
    dispatcher = InertDispatcher()
    client = TestClient(create_app(env.cfg, env.db, dispatcher, env.herdr, b"q" * 32, remotes=manager), client=("127.0.0.1", 5000))
    page = client.get("/machines/machine", headers=HDR)
    assert "Sin consulta de agentes" in page.text and "Consultar agentes ahora" in page.text
    form = fields(page, "/availability")
    assert client.post("/machines/machine/availability", data={**form, "csrf": "bad"}, headers=HDR).status_code == 403
    assert client.post("/machines/machine/availability", data=form, headers={**HDR, "origin": "https://evil.invalid"}).status_code == 403
    assert len(manager.transport.calls) == 1
    for _ in range(2):
        page = client.post("/machines/machine/availability", data=form, headers=HDR)
        assert page.status_code == 200
        assert "Inactivo observado" in page.text and "Coincide con el vínculo y el hilo nativo" in page.text
    assert len(manager.transport.calls) == 2
    for path in ("/machines", "/machines/machine", "/machines/machine/jobs", "/machines/machine"):
        page = client.get(path, headers=HDR)
        assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert len(manager.transport.calls) == 2
    assert "Observación retenida, no estado en vivo" in page.text
    assert "Cero encargos no significa agente libre" in page.text
    assert "preflight" in page.text and "Fecha de consulta" in page.text
    assert not env.db.rows("SELECT * FROM jobs") and not env.herdr.prompts and not dispatcher.wakes
    manager.transport.failure = RuntimeError("SECRET RUNTIME ERROR")
    page = client.post("/machines/machine/availability", data=fields(page, "/availability"), headers=HDR)
    assert "Inactivo observado" not in page.text and "No se pudo consultar" in page.text
    assert "SECRET" not in page.text


class RealBridgeLoopback:
    def __init__(self, service): self.service = service; self.calls = []
    def call(self, machine, request, secret):
        self.calls.append(deepcopy(request))
        return self.service.handle(request)


@pytest.mark.parametrize("change", ["busy", "native_identity", "reservation", "pending_job"])
def test_idle_observation_never_bypasses_real_bridge_preflight(local, tmp_path, change):
    service, adapter, herdr, project, db = local
    manager = RemoteMachineManager(SimpleNamespace(data_dir=tmp_path / "central", public_origin="https://central.tailtest.ts.net"),
                                   secret_provider=lambda _: b"x" * 32)
    cfg = replace(service.cfg, authority_id=manager.authority_id, machine_id="machine")
    service = rb.BridgeService(cfg, rb.Journal(tmp_path / "central-journal.sqlite", "machine", manager.authority_id), adapter, b"x" * 32)
    manager.transport = RealBridgeLoopback(service)
    manager.register({"id": "machine", "address": "machine.tailtest.ts.net", "projects": ["demo"], "agents": {"demo": ["worker"]}},
                     "register-machine-0001", "owner")
    manager.verify("machine", 1, "owner", "verify-machine-00001")
    m = observe(manager)
    assert row(m)["phase"] == "idle"
    m = manager.action("machine", "activate", m["revision"], "activate-machine-001", "owner")
    if change == "busy": herdr.phase = "working"
    elif change == "native_identity": herdr.thread = "different-native-thread"
    elif change == "reservation":
        # Use the existing queue's reservation schema, not a second local gate.
        jid, _ = db.create_job(dedup_key="other-job", project_id="demo", agent_id="worker", title="Pending", instructions="No execution", criteria=["x"], created_by="test")
        assert db.reserve_next() == jid
    else:
        db.create_job(dedup_key="other-job", project_id="demo", agent_id="worker", title="Pending", instructions="No execution", criteria=["x"], created_by="test")
    with pytest.raises(rb.RemoteBridgeError):
        manager.dispatch("machine", {"project_id": "demo", "agent_id": "worker", "thread_id": "thread1", "title": "No execution",
                                     "instructions": "Must be blocked by current preflight", "criteria": ["No prompt"]}, "dispatch-machine-001", "owner")
    assert herdr.prompts == []
    assert service.journal.lookup(manager.transport.calls[-1]["command_id"]) is None


def test_retained_observation_age_changes_without_new_io_or_idle_inference(central):
    m = observe(central)
    before = len(central.transport.calls)
    assert presentation(m, now=1020)[0]["age_label"] == "hace 20 s"
    assert presentation(m, now=1180)[0]["age_label"] == "hace 3 min"
    assert presentation(m, now=200000)[0]["age_label"] == "hace 2 días"
    assert presentation(m, now=900)[0]["age_label"] == "hace 0 s"
    assert len(central.transport.calls) == before


def test_delayed_discovery_does_not_block_other_machine_or_same_machine_scope(central):
    import threading
    entered, release = threading.Event(), threading.Event()
    other = central.register({"id": "other", "address": "other.tailtest.ts.net", "projects": ["demo"],
                              "agents": {"demo": ["worker"]}}, "register-other-00001", "owner")
    other = central.verify("other", other["revision"], "owner", "verify-other-000001")
    old = central.transport.call
    def delayed(machine, request, secret):
        if request["operation"] == "discover_agents" and machine["id"] == "machine":
            entered.set()
            assert release.wait(5)
        return old(machine, request, secret)
    central.transport.call = delayed
    with ThreadPoolExecutor(3) as pool:
        discovery = pool.submit(central.discover_agents, "machine", 2, "owner", "observe-machine-0001")
        assert entered.wait(5)
        try:
            # Independent control finishes while the network response is held.
            pause = pool.submit(central.action, "other", "pause", other["revision"], "pause-other-000001", "owner")
            assert pause.result(timeout=2)["status"] == "paused"
            m = central.get_machine("machine")
            assert row(m)["phase"] == "unknown"
            change = pool.submit(central.configure, "machine", {"projects": ["demo"], "agents": {"demo": []}},
                                 m["revision"], "owner", "scope-machine-00001")
            changed = change.result(timeout=2)
            assert changed["availability"] == {}
        finally:
            release.set()
        assert discovery.result()["availability"] == {}
    assert central.get_machine("machine")["agents"] == {"demo": []}
    assert central.get_machine("machine")["revision"] == changed["revision"]


def test_interrupted_query_keeps_unknown_and_same_key_never_repeats(central):
    observe(central)
    before = central.get_machine("machine")["revision"]
    def crash(*args): raise KeyboardInterrupt()
    central.transport.call = crash
    with pytest.raises(KeyboardInterrupt):
        central.discover_agents("machine", before, "owner", "observe-machine-0002")
    m = central.get_machine("machine")
    assert row(m)["phase"] == "unknown" and m["availability"]["demo"]["checked_at"] is None
    # A fresh process reads the durable claim without calling the broken transport.
    resumed = RemoteMachineManager(central.cfg, transport=central.transport, secret_provider=central.secret_provider)
    repeated = resumed.discover_agents("machine", before, "owner", "observe-machine-0002")
    assert repeated == m


def test_newer_query_result_wins_when_old_response_arrives_late(central):
    import threading
    entered, release = threading.Event(), threading.Event()
    old = central.transport.call
    calls = []
    def delayed(machine, request, secret):
        answer = old(machine, request, secret)
        calls.append(request)
        if len(calls) == 1:
            entered.set()
            # This tests response ordering, not SQLite fsync speed. Keep the
            # first response held until the second completes, even under I/O.
            assert release.wait(30)
        else:
            answer["result"]["agents"][0]["phase"] = "working"
        return answer
    central.transport.call = delayed
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(central.discover_agents, "machine", 2, "owner", "observe-machine-0001")
        assert entered.wait(15)
        try:
            second = pool.submit(observe, central, "observe-machine-0002")
            assert row(second.result(timeout=15))["phase"] == "working"
        finally:
            release.set()
        assert row(first.result())["phase"] == "working"
    assert row(central.get_machine("machine"))["phase"] == "working"


@pytest.mark.parametrize("bad", [None, [], {}, 123, True])
def test_corrupt_persisted_projection_fields_stay_unknown_without_breaking_get(central, bad):
    m = observe(central)
    m["availability"]["demo"].update(checked_at=bad, diagnostic=bad)
    row(m).update(phase=bad, identity=bad, diagnostic=bad)
    projected = presentation(m)
    assert projected[0]["agents"][0]["phase_label"] == "Desconocido"
    assert projected[0]["agents"][0]["identity_label"] == "No comprobada"
