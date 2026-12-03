"""Mock-based complement to the real Herdr integration tests (see scripts/)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from orchestrator import config as config_mod
from orchestrator import engine as engine_mod
from orchestrator.db import DB
from orchestrator.dispatcher import Dispatcher
from orchestrator.engine import Engine
from orchestrator.faults import Faults
from orchestrator.herdr import HerdrError, HerdrUnavailable


class SimulatedCrash(BaseException):
    pass


class FakeHerdr:
    socket = "/fake/herdr.sock"

    def __init__(self):
        self.conversations: dict[str, dict | None] = {}
        self.agents: dict[str, dict] = {}
        self.transcript: dict[str, str] = {}
        self.prompts: list[tuple[str, str]] = []
        self.down = False
        self.on_prompt = None
        self.lock = threading.Lock()

    def _chk(self):
        if self.down:
            raise HerdrUnavailable("server_not_running", "down")

    def agent_get(self, name, *, timeout=None):
        self._chk()
        a = self.agents.get(name)
        return dict(a) if a else None

    def agent_list(self):
        return list(self.agents.values())

    def pane_get(self, pane):
        return None

    def conversation_of(self, pane, info=None):
        return self.conversations.get(pane)

    workspaces: list = []
    created: list = []
    on_create = None

    def workspace_list(self):
        self._chk()
        return [w for w, _ in self.workspaces]

    def pane_list(self, workspace_id):
        return next(p for w, p in self.workspaces if w["workspace_id"] == workspace_id)

    def workspace_create(self, cwd, label, env):
        self._chk()
        if self.on_create:
            self.on_create(label)
        self.created = [*self.created, label]
        return {"workspace": {"workspace_id": "w1"}, "root_pane": {"pane_id": "w1:p1", "terminal_id": "t1"}}

    def agent_start(self, name, kind, pane, args, timeout_ms):
        self._chk()
        self.agents[name] = {"name": name, "agent_status": "idle", "pane_id": pane, "terminal_id": "t1",
                             "workspace_id": "w1", "cwd": "/x"}
        return {"agent": dict(self.agents[name])}

    def agent_prompt(self, name, text):
        self._chk()
        a = self.agents.get(name)
        if a is None:
            raise HerdrError("agent_not_found", name)
        if a["agent_status"] == "blocked":
            raise HerdrError("agent_blocked", name)
        with self.lock:
            self.prompts.append((name, text))
            self.transcript[name] = self.transcript.get(name, "") + "\n› " + text
        a["agent_status"] = "working"
        if self.on_prompt:
            self.on_prompt(name, text)
        return {"agent": dict(a)}

    def agent_read_visible(self, name):
        return self.agent_read(name)

    def agent_read(self, name, lines=200, *, timeout=None):
        self._chk()
        return self.transcript.get(name, "") + "\n\x1b[31m<script>alert(1)</script>\x1b[0m"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    cfgfile = tmp_path / "config" / "o.toml"
    cfgfile.parent.mkdir()
    cfgfile.write_text(f"""
[server]
host = "127.0.0.1"
port = 1
public_origin = "https://h.example:9443"
allowed_hosts = ["h.example:9443"]
[auth]
allowed_logins = ["ok@example.com"]
[storage]
data_dir = "{tmp_path / 'var'}"
[dispatch]
poll_interval_s = 0.01
no_result_grace_s = 0.2
[[projects]]
id = "demo"
path = "{proj}"
[[projects]]
id = "other"
path = "{tmp_path}"
[[agents]]
id = "a1"
kind = "codex"
projects = ["demo", "other"]
[[agents]]
id = "a2"
kind = "codex"
projects = ["demo"]
""")
    cfg = config_mod.load(cfgfile)
    cfg.data_dir.mkdir()
    monkeypatch.setattr(engine_mod, "SLICE_S", 0.5)
    # Generic workflow tests permit an incomplete capture; do not spend 20 real
    # seconds when their fake agent stays working. Settling assertions use an
    # explicit logical clock and production limits (see run_happy_capture).
    monkeypatch.setattr(engine_mod, "FINAL_OUTPUT_WAIT_S", 0.03)
    monkeypatch.setattr(engine_mod, "FINAL_OUTPUT_QUIET_S", 0.005)

    def crash(code):
        raise SimulatedCrash(code)

    class Env:
        pass

    e = Env()
    e.cfg, e.proj = cfg, proj
    e.db = DB(cfg.data_dir / "app.sqlite")
    e.faults = Faults(cfg.data_dir / "faults.json", crash=crash)
    e.herdr = FakeHerdr()

    def new_engine():
        conn = sqlite3.connect(cfg.data_dir / "ck.sqlite", check_same_thread=False)
        saver = SqliteSaver(conn)
        saver.setup()
        return Engine(cfg, e.db, e.herdr, e.faults, saver, sleep=lambda s: time.sleep(0.005))

    e.new_engine = new_engine
    e.engine = new_engine()
    return e


def until(pred, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def submit(e, key="k" * 20, agent="a1", project="demo"):
    jid, created = e.db.create_job(dedup_key=key, project_id=project, agent_id=agent, title="t",
                                   instructions="haz algo", criteria=["c1", "c2"], created_by="ok@example.com")
    return jid, created


def write_result(e, jid, status="completed", met=(True, True), nonce=None):
    job = e.db.job(jid)
    d = e.proj / ".orq" / "results"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{jid}.json").write_text(json.dumps({
        "job_id": jid, "nonce": nonce or job["nonce"], "status": status, "summary": "ok",
        "criteria": [{"id": i + 1, "met": m, "evidence": "e"} for i, m in enumerate(met)]}))


def test_dedup_same_key_returns_same_job(env):
    a, c1 = submit(env)
    b, c2 = submit(env)
    assert a == b and c1 and not c2
    assert len(env.db.jobs()) == 1


def test_reservation_serializes_agent_and_project(env):
    j1, _ = submit(env, "a" * 20, agent="a1", project="demo")
    j2, _ = submit(env, "b" * 20, agent="a1", project="other")   # same agent
    j3, _ = submit(env, "c" * 20, agent="a2", project="demo")    # same project
    assert env.db.reserve_next() == j1
    assert env.db.reserve_next() is None
    env.db.release(j1)
    assert env.db.reserve_next() == j2
    assert env.db.reserve_next() == j3


def test_pause_blocks_new_dispatch_only(env):
    j1, _ = submit(env, "a" * 20)
    env.db.set_paused(True, "t")
    assert env.db.reserve_next() is None
    env.db.set_paused(False, "t")
    assert env.db.reserve_next() == j1


def run_happy_capture(env, monkeypatch):
    """Exercise the real graph with logical capture time, not a 30 ms disk race.

    Replace only engine.py's module reference, never time.monotonic globally:
    LangGraph, SQLite, threading and the rest of the test runner keep real time.
    Other workflow fixtures may time out capture; this test must prove settling.
    """
    clock = [0.0]
    epoch = time.time()
    monkeypatch.setattr(engine_mod, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(engine_mod, "now", lambda: epoch + clock[0])
    monkeypatch.setattr(engine_mod, "FINAL_OUTPUT_WAIT_S", 20.0)
    monkeypatch.setattr(engine_mod, "FINAL_OUTPUT_QUIET_S", 1.0)
    jid, _ = submit(env)
    assert env.db.reserve_next() == jid
    next_jid, _ = submit(env, "next-capture-job-key-123")
    response_at = [None]
    literal = "SIMULATED FINAL ANSWER: 2 + 3 = 5"

    def sent(name, prompt):
        write_result(env, jid)
        # The receipt exists while the agent still works on its terminal reply.
        response_at[0] = clock[0] + 0.2
        env.herdr.transcript[name] += "\nAdded .orq/results/receipt.json; Working"

    def advance(seconds):
        if response_at[0] is None:
            return  # fake startup is immediate; only the capture phase needs logical time
        clock[0] += seconds
        if clock[0] >= response_at[0]:
            name = "orq-a1-demo"
            env.herdr.transcript[name] = literal
            env.herdr.agents[name]["agent_status"] = "done"

    original_read = env.herdr.agent_read
    samples = []
    def read(name, *args, **kwargs):
        assert env.db.reserve_next() is None, "capture released resources before reading"
        text = original_read(name, *args, **kwargs)
        samples.append(text)
        return text

    env.engine.sleep = advance
    env.herdr.on_prompt = sent
    env.herdr.agent_read = read
    outcome, *_ = env.engine.run(jid, "new")
    job = env.db.job(jid)
    capture = env.db.intent(jid, "send_prompt")["detail"]["final_output_capture"]
    assert outcome == "done" and job["status"] == "succeeded"
    assert len(env.herdr.prompts) == 1
    assert env.db.reservations() == []
    assert capture["state"] == "settled" and capture["limit_s"] == 20.0
    assert capture["samples"] >= 3 and "Working" in samples[0]
    assert literal in job["output_text"] and "Working" not in job["output_text"]
    assert "<script>" in job["output_text"] and "\x1b" not in job["output_text"]
    assert json.loads(job["result_json"])["data"]["summary"] == "ok"  # not substituted for terminal output
    assert env.db.reserve_next() == next_jid
    return job, capture


def test_happy_path_requires_bound_result(env, monkeypatch):
    run_happy_capture(env, monkeypatch)


def test_idle_without_result_is_not_success(env):
    jid, _ = submit(env)
    env.db.reserve_next()

    def go_idle(n, t):
        env.herdr.agents[n]["agent_status"] = "idle"
    env.herdr.on_prompt = go_idle
    outcome, iid, value = env.engine.run(jid, "new")
    assert outcome == "interrupted" and value["kind"] == "no_result"
    assert env.db.job(jid)["status"] == "needs_decision"
    outcome, *_ = env.engine.run(jid, "answer", {"choice": "mark_failed", "by": "ok@example.com"})
    assert env.db.job(jid)["status"] == "failed"


def test_wrong_nonce_or_unmet_criteria_fails(env):
    jid, _ = submit(env)
    env.db.reserve_next()
    env.herdr.on_prompt = lambda n, t: write_result(env, jid, met=(True, False))
    env.engine.run(jid, "new")
    job = env.db.job(jid)
    assert job["status"] == "failed" and "no cumplidos" in job["status_detail"]


def test_crash_after_send_reconciles_without_resend(env):
    jid, _ = submit(env)
    env.db.reserve_next()
    env.faults.path.write_text(json.dumps({"crash_after_send": True}))
    with pytest.raises(SimulatedCrash):
        env.engine.run(jid, "new")
    assert env.db.intent(jid, "send_prompt")["state"] == "in_flight"
    eng2 = env.new_engine()  # controller restart
    env.herdr.on_prompt = None
    env.herdr.agents["orq-a1-demo"]["agent_status"] = "working"
    threading.Timer(0.1, lambda: write_result(env, jid)).start()
    snap = eng2.state(jid)
    assert snap.next  # resumable from checkpoint
    outcome, *_ = eng2.run(jid, "recover")
    assert env.db.job(jid)["status"] == "succeeded"
    assert len(env.herdr.prompts) == 1
    assert env.db.intent(jid, "send_prompt")["detail"]["confirmed_by"] == "reconciliation"


def test_crash_before_send_is_uncertain_then_human_resend(env):
    jid, _ = submit(env)
    env.db.reserve_next()
    env.faults.path.write_text(json.dumps({"crash_before_send": True}))
    with pytest.raises(SimulatedCrash):
        env.engine.run(jid, "new")
    eng2 = env.new_engine()
    outcome, iid, value = eng2.run(jid, "recover")
    assert outcome == "interrupted" and value["kind"] == "uncertain_send"
    assert env.db.job(jid)["status"] == "uncertain" and len(env.herdr.prompts) == 0
    env.herdr.on_prompt = lambda n, t: write_result(env, jid)
    eng2.run(jid, "answer", {"choice": "resend", "by": "ok@example.com"})
    assert env.db.job(jid)["status"] == "succeeded" and len(env.herdr.prompts) == 1


def test_busy_agent_waits_and_never_prompts(env):
    jid, _ = submit(env)
    env.db.reserve_next()
    env.herdr.agents["orq-a1-demo"] = {"agent_status": "working", "pane_id": "w1:p1"}
    t = threading.Thread(target=env.engine.run, args=(jid, "new"), daemon=True)
    t.start()
    assert until(lambda: env.db.job(jid)["status"] == "waiting_agent")
    time.sleep(0.3)
    assert env.herdr.prompts == []
    env.herdr.on_prompt = lambda n, tx: write_result(env, jid)
    env.herdr.agents["orq-a1-demo"]["agent_status"] = "idle"
    t.join(5)
    assert env.db.job(jid)["status"] == "succeeded" and len(env.herdr.prompts) == 1


def test_blocked_agent_is_reported_not_approved(env):
    jid, _ = submit(env)
    env.db.reserve_next()

    def block(n, t):
        env.herdr.agents[n]["agent_status"] = "blocked"
    env.herdr.on_prompt = block
    t = threading.Thread(target=env.engine.run, args=(jid, "new"), daemon=True)
    t.start()
    assert until(lambda: env.db.job(jid)["status"] == "blocked")
    job = env.db.job(jid)
    assert job["status"] == "blocked" and "pendiente" in job["blocked_reason"]
    env.herdr.agents["orq-a1-demo"]["agent_status"] = "working"
    write_result(env, jid)
    t.join(5)
    assert env.db.job(jid)["status"] == "succeeded"


def test_herdr_down_retries_without_duplicate(env):
    jid, _ = submit(env)
    env.db.reserve_next()
    env.herdr.down = True
    env.herdr.on_prompt = lambda n, t: write_result(env, jid)
    t = threading.Thread(target=env.engine.run, args=(jid, "new"), daemon=True)
    t.start()
    assert until(lambda: "Herdr no accesible" in (env.db.job(jid)["status_detail"] or ""))
    assert "Herdr no accesible" in (env.db.job(jid)["status_detail"] or "")
    env.herdr.down = False
    t.join(10)
    assert env.db.job(jid)["status"] == "succeeded" and len(env.herdr.prompts) == 1


def test_dispatcher_recovery_parks_interrupts(env):
    jid, _ = submit(env)
    env.db.reserve_next()
    env.faults.path.write_text(json.dumps({"crash_before_send": True}))
    with pytest.raises(SimulatedCrash):
        env.engine.run(jid, "new")
    d = Dispatcher(env.db, env.new_engine(), 0.01)
    d.recover()
    assert until(lambda: env.db.job(jid)["status"] == "needs_decision" and not d.busy(jid))
    job = env.db.job(jid)
    assert job["status"] == "needs_decision" and json.loads(job["decision_json"])["kind"] == "uncertain_send"
    d2 = Dispatcher(env.db, env.new_engine(), 0.01)
    d2.recover()  # a parked interrupt is not re-run on restart
    time.sleep(0.1)
    assert len(env.herdr.prompts) == 0


# ------------------------------------------------------------------- web
from starlette.testclient import TestClient  # noqa: E402

from orchestrator.web import create_app  # noqa: E402

H = {"host": "h.example:9443", "tailscale-user-login": "ok@example.com"}


@pytest.fixture()
def client(env):
    d = Dispatcher(env.db, env.engine, 0.01)
    app = create_app(env.cfg, env.db, d, env.herdr, b"s" * 32)
    return TestClient(app, client=("127.0.0.1", 5000)), env


def test_auth_rejections(client):
    c, _ = client
    assert c.get("/", headers={"host": "h.example:9443"}).status_code == 403
    assert c.get("/", headers={**H, "tailscale-user-login": "evil@example.com"}).status_code == 403
    assert c.get("/", headers={**H, "host": "127.0.0.1:47613"}).status_code == 403
    r = c.get("/", headers=H)
    assert r.status_code == 200 and "default-src 'none'" in r.headers["content-security-policy"]
    assert c.get("/healthz").json() == {"ok": True}


def test_csrf_and_origin(client):
    c, env = client
    data = {"request_key": "x" * 20, "project": "demo", "agent": "a1", "title": "t", "instructions": "i",
            "criteria": "c"}
    assert c.post("/jobs", headers={**H, "origin": "https://h.example:9443"}, data=data).status_code == 403
    page = c.get("/", headers=H).text
    tok = page.split('name="csrf" value="')[1].split('"')[0]
    assert c.post("/jobs", headers={**H, "origin": "https://evil.example"}, data={**data, "csrf": tok}).status_code == 403
    r = c.post("/jobs", headers={**H, "origin": "https://h.example:9443"}, data={**data, "csrf": tok},
               follow_redirects=False)
    assert r.status_code == 303
    r2 = c.post("/jobs", headers={**H, "origin": "https://h.example:9443"}, data={**data, "csrf": tok},
                follow_redirects=False)
    assert r2.headers["location"] == r.headers["location"] + "?dup=1"
    assert len(env.db.jobs()) == 1


def test_output_is_escaped(client):
    c, env = client
    jid, _ = submit(env)
    env.db.update_job(jid, output_text="<script>alert(1)</script>", title="<b>x</b>")
    html = c.get(f"/jobs/{jid}", headers=H).text
    assert "<script>alert(1)" not in html and "&lt;script&gt;" in html and "<b>x</b>" not in html

def test_ensure_agent_intent_recorded_before_workspace_create(env):
    jid, _ = submit(env)
    env.db.reserve_next()
    seen = []
    env.herdr.on_create = lambda label: seen.append(env.db.intent(jid, "ensure_agent"))
    env.herdr.on_prompt = lambda n, t: write_result(env, jid)
    env.engine.run(jid, "new")
    assert seen and seen[0]["state"] == "in_flight" and seen[0]["detail"]["stage"] == "workspace_create"
    assert env.db.intent(jid, "ensure_agent")["state"] == "done"
    assert env.db.job(jid)["status"] == "succeeded"


def test_existing_orchestrator_workspace_is_reused_not_duplicated(env):
    jid, _ = submit(env)
    env.db.reserve_next()
    # As if a crash happened after workspace_create but before its refs were stored.
    env.herdr.workspaces = [({"workspace_id": "w9", "label": "orq-demo-a1"},
                             [{"pane_id": "w9:p1", "agent": None, "agent_status": "unknown"}])]
    env.herdr.on_prompt = lambda n, t: write_result(env, jid)
    env.engine.run(jid, "new")
    assert env.herdr.created == []
    assert env.herdr.agents["orq-a1-demo"]["pane_id"] == "w9:p1"
    assert env.db.job(jid)["status"] == "succeeded"


def test_healthz_has_security_headers(client):
    c, _ = client
    r = c.get("/healthz")
    assert r.json() == {"ok": True} and r.headers["x-frame-options"] == "DENY"


def test_control_state_is_read_only_and_robust(tmp_path):
    import hashlib

    from orchestrator import control
    p = tmp_path / "state.json"
    data = {"schema": "s", "source": "src", "controls": {"abc": {
        "commit": "c1", "observed_at": "2026-01-01", "acceptance": {"id": "A1", "executor_id": "x"},
        "completion": None}}}
    p.write_text(json.dumps({"data": data, "sha256": hashlib.sha256(control.canonical(data)).hexdigest()}))
    before = p.read_bytes()
    s = control.read_state(p)
    assert s["ok"] and s["integrity"] and s["controls"][0]["state"] == "UNKNOWN"
    assert p.read_bytes() == before
    p.write_text(json.dumps({"data": data, "sha256": "0" * 64}))
    assert control.read_state(p)["integrity"] is False
    p.write_text("[1, 2]")
    assert control.read_state(p)["ok"] is False
    assert control.read_state(tmp_path / "missing.json")["ok"] is False
