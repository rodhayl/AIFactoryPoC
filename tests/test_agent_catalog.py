"""Discovery projection and HTTP acceptance using inert Herdr; never real agents."""
from __future__ import annotations

import re
import json
from dataclasses import replace
from html.parser import HTMLParser
from types import SimpleNamespace

import pytest

from orchestrator.agent_catalog import discover
from orchestrator.herdr import Herdr, HerdrError, HerdrTimeout, HerdrUnavailable
from test_orchestrator import env  # noqa: F401
from test_workspace import HDR, client, job


def observed(name="orq-a1-demo", status="idle", **fields):
    return {"name": name, "agent_status": status, "pane_id": "pane-" + name,
            "terminal_id": "terminal-" + name, "workspace_id": "ws1", "kind": "codex", **fields}


def catalog(env, records=(), *, reservations=None, paused=False, filters=None):
    env.herdr.agent_list = lambda: list(records)
    return discover(env.herdr, env.cfg, reservations or {}, paused, filters or {}, clock=lambda: 123)


def row(data, name="orq-a1-demo"):
    return next(r for r in data["rows"] if r["name"] == name)


def test_union_of_all_observed_and_configured_without_duplicate_managed_row(env):
    records = [observed(), observed("codex3"), observed("droid7", "working", kind="droid"),
               observed("future-agent", kind="future-kind")]
    data = catalog(env, records)
    assert len(data["rows"]) == 6  # 3 configured + 3 external, not 7
    assert data["observed_count"] == 4 and data["configured_count"] == 3
    assert data["observed_at"] == 123 and data["query_ok"]
    assert row(data)["configured"] and row(data)["observed"]
    assert row(data, "codex3")["configured"] is False
    assert row(data, "future-agent")["kind"] == "future-kind"
    assert row(data, "orq-a1-other")["status_label"] == "No observado en esta consulta"


def test_deduplicates_identical_records_but_preserves_conflicting_identity(env):
    a = observed()
    data = catalog(env, [a, a.copy(), {**a, "pane_id": "other-pane"}])
    assert data["observed_count"] == 2
    matches = [r for r in data["rows"] if r["name"] == a["name"]]
    assert len(matches) == 2 and all(r["ambiguous"] for r in matches)
    assert all("no se puede afirmar" in r["availability"] for r in matches)


@pytest.mark.parametrize("name", ["a1", "orq-a1-demo-extra", " ORQ-a1-demo", " orq-a1-demo", "orq-a1-demo "])
def test_no_binding_from_path_kind_prefix_case_or_whitespace(env, name):
    item = row(catalog(env, [observed(name, cwd=str(env.proj))]), name)
    assert not item["configured"] and not item["dispatch_configured"]
    assert item["project_id"] == "" and item["agent_id"] == ""
    assert "Sólo observación" in item["availability"]


@pytest.mark.parametrize(("state", "expected"), [
    ("working", "Ocupado"), ("blocked", "no se conceden permisos"),
    ("idle", "volver a comprobar"), ("done", "volver a comprobar"),
    ("unknown", "desconocida"), ("future-state", "desconocida"), ("", "desconocida")])
def test_configuration_and_observed_availability_are_separate(env, state, expected):
    item = row(catalog(env, [observed(status=state)]))
    assert item["dispatch_configured"] and expected in item["availability"]


def test_pause_and_all_reservation_dimensions_are_visible(env):
    reservations = {"agent:a1": "ja", "project:demo": "jp", "conversation:orq-a1-demo": "jc"}
    item = row(catalog(env, [observed()], reservations=reservations))
    assert [r["job_id"] for r in item["reservations"]] == ["ja", "jp", "jc"]
    assert "reserva" in item["availability"]
    item = row(catalog(env, [observed()], reservations=reservations, paused=True))
    assert "pausados" in item["availability"] and len(item["reservations"]) == 3


def test_partial_response_keeps_identifiable_sessions_and_unknown_absence(env):
    data = catalog(env, [None, 1, {}, {"name": 77}, observed("outside"), {"pane_id": "nameless"}])
    assert data["partial"] and data["observed_count"] == 2
    assert row(data)["status_label"] == "Sin consulta fiable"
    assert row(data, "outside")["observed"]
    assert row(data, "")["pane"] == "nameless"
    assert data["warnings"]


def test_supported_aliases_and_only_display_allowlist(env):
    data = catalog(env, [{"agent": "outside", "agent_kind": "grok", "agent_status": "idle",
                          "env": {"SECRET": "must-not-appear"}, "api_key": "must-not-appear",
                          "transcript": "must-not-appear", "agent_session": {"value": "private-session"}}])
    assert row(data, "outside")["kind"] == "grok"
    assert "must-not-appear" not in str(data) and "private-session" not in str(data)


@pytest.mark.parametrize("error", [HerdrUnavailable("server_not_running", "private details"),
                                  HerdrTimeout("timeout", "private details"),
                                  HerdrError("bad_output", "private details"),
                                  ValueError("private details"), KeyError("private details"),
                                  TypeError("private details")])
def test_failure_keeps_configuration_but_never_claims_empty_or_available(env, error):
    def fail():
        raise error
    env.herdr.agent_list = fail
    data = discover(env.herdr, env.cfg, {}, False, {})
    assert not data["query_ok"] and len(data["rows"]) == 3
    assert all(r["status_label"] == "Sin consulta fiable" for r in data["rows"])
    assert all(r["availability"] == "Disponibilidad desconocida." for r in data["rows"])
    assert "private details" not in str(data)


@pytest.mark.parametrize("bad", [None, {}, "malformed"])
def test_non_list_response_is_not_a_successful_empty_inventory(env, bad):
    env.herdr.agent_list = lambda: bad
    data = discover(env.herdr, env.cfg, {}, False, {})
    assert not data["query_ok"]


def test_filters_only_use_explicit_configuration_and_search_live_fields(env):
    records = [observed(), observed("outside", cwd=str(env.proj))]
    data = catalog(env, records, filters={"project": "demo"})
    assert {r["name"] for r in data["rows"]} == {"orq-a1-demo", "orq-a2-demo"}
    data = catalog(env, records, filters={"agent": "a1"})
    assert {r["name"] for r in data["rows"]} == {"orq-a1-demo", "orq-a1-other"}
    for query in ("OUTSIDE", "pane-outside", "terminal-outside", str(env.proj)):
        data = catalog(env, records, filters={"q": query})
        assert [r["name"] for r in data["rows"]] == ["outside"]
    assert not catalog(env, records, filters={"q": "absent"})["rows"]


def test_no_profiles_still_discovers_all_agents_and_no_agents_is_legitimate(env):
    env.cfg = replace(env.cfg, agents={})
    assert len(catalog(env, [observed("a"), observed("b")])["rows"]) == 2
    data = catalog(env)
    assert data["query_ok"] and data["rows"] == [] and data["configured_count"] == 0


class InventoryDOM(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.rows, self.posts = [], []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr" and "data-agent-name" in attrs:
            self.rows.append(attrs)
        if tag == "form" and attrs.get("method") == "post":
            self.posts.append(attrs.get("action"))


def test_http_catalog_reads_once_no_other_herdr_calls_and_no_state_or_dispatch_changes(env, monkeypatch):
    calls = []
    def listed():
        calls.append("list")
        return [observed(), observed("codex3", "working")]
    def forbidden(*args, **kwargs):
        raise AssertionError("Discovery must not use this operation")
    monkeypatch.setattr(env.herdr, "agent_list", listed)
    for method in ("agent_get", "pane_get", "conversation_of", "workspace_list", "pane_list",
                   "workspace_create", "agent_start", "agent_prompt", "agent_read", "agent_read_visible"):
        monkeypatch.setattr(env.herdr, method, forbidden)
    active = job(env, "active")
    assert env.db.reserve_next() == active["id"]
    c, dispatch = client(env)
    before = list(env.db.conn().iterdump())
    response = c.get("/agents", headers=HDR)
    assert response.status_code == 200
    dom = InventoryDOM(response.text)
    assert len(dom.rows) == 4 and dom.posts == []
    assert {r["data-agent-name"]: r["data-configured"] for r in dom.rows}["codex3"] == "false"
    assert active["id"] in response.text
    assert calls == ["list"]
    assert list(env.db.conn().iterdump()) == before
    assert dispatch.wakes == 0 and dispatch.launches == []


def test_http_failure_after_success_does_not_show_stale_observation(env):
    env.herdr.agent_list = lambda: [observed("codex3")]
    c, _ = client(env)
    assert "codex3" in c.get("/agents", headers=HDR).text
    def fail():
        raise HerdrUnavailable("down", "secret cli output")
    env.herdr.agent_list = fail
    text = c.get("/agents", headers=HDR).text
    assert "codex3" not in text and "secret cli output" not in text
    assert "Número de sesiones desconocido" in text and "No se pudo consultar Herdr" in text
    assert "Sin consulta fiable" in text


def test_http_escapes_observed_content_and_does_not_expose_unlisted_metadata(env):
    injected = '<script>alert("bad")</script>'
    env.herdr.agent_list = lambda: [observed(injected, cwd=injected, env={"key": "do-not-expose"})]
    c, _ = client(env)
    response = c.get("/agents?q=%3Cscript%3E", headers=HDR)
    assert response.status_code == 200
    assert injected not in response.text and "&lt;script&gt;" in response.text
    assert "do-not-expose" not in response.text
    assert response.headers["cache-control"] == "no-store"


def test_discovery_never_adds_external_agent_to_dispatch_options_or_authority(env):
    env.herdr.agent_list = lambda: [observed("codex3")]
    c, dispatch = client(env)
    assert "codex3" in c.get("/agents", headers=HDR).text
    form = c.get("/jobs/new", headers=HDR).text
    assert "codex3" not in form
    csrf = re.search(r'name="csrf" value="([^"]+)"', form).group(1)
    response = c.post("/jobs", headers=HDR, data={"csrf": csrf, "request_key": "a" * 20,
        "project": "demo", "agent": "codex3", "title": "No unauthorized destination",
        "instructions": "Test only", "criteria": "One criterion"})
    assert response.status_code == 400 and "Agente no autorizado" in response.text
    assert env.db.jobs() == [] and dispatch.wakes == 0


def test_catalog_auth_blocks_unauthorized_requests_before_discovery(env):
    def forbidden():
        raise AssertionError("No authorized inventory read")
    env.herdr.agent_list = forbidden
    c, _ = client(env)
    assert c.get("/agents", headers={**HDR, "tailscale-user-login": "no@example.com"}).status_code == 403


def test_http_live_search_and_clear_filter_link(env):
    env.herdr.agent_list = lambda: [observed("codex3"), observed("droid7")]
    c, _ = client(env)
    response = c.get("/agents?q=CODEX3", headers=HDR)
    assert [r["data-agent-name"] for r in InventoryDOM(response.text).rows] == ["codex3"]
    assert 'href="/agents">Ver todos / actualizar' in response.text
    response = c.get("/agents?project=demo", headers=HDR)
    assert len(InventoryDOM(response.text).rows) == 2
    assert "no inferidas" in response.text


def test_no_inventory_window_or_implicit_config_registration(env):
    records = [observed(f"outside-{n:03d}") for n in range(250)]
    data = catalog(env, records)
    assert data["observed_count"] == 250 and len(data["rows"]) == 253
    assert data["configured_count"] == 3 and len(env.cfg.agents) == 2


def test_cli_adapter_boundary_uses_only_agent_list(env, monkeypatch):
    calls = []
    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({
            "result": {"agents": [observed("codex3"), observed()]}}))
    monkeypatch.setattr("orchestrator.herdr.subprocess.run", run)
    adapter = Herdr("/inert/herdr", "/inert/socket", 3)
    data = discover(adapter, env.cfg, {}, False, {})
    assert row(data, "codex3")["observed"] and row(data)["configured"]
    assert len(calls) == 1 and calls[0][0] == ["/inert/herdr", "agent", "list"]
    assert calls[0][1]["env"]["HERDR_SOCKET_PATH"] == "/inert/socket"
    assert "shell" not in calls[0][1] and calls[0][1]["timeout"] == 3
