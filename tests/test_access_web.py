import html
import json
import re
from dataclasses import replace

import pytest
from starlette.testclient import TestClient

from orchestrator.access import SETTING
from orchestrator.web import create_app
from orchestrator.dispatcher import Dispatcher
from test_orchestrator import env, H


@pytest.fixture
def access_client(env):
    app = create_app(env.cfg, env.db, Dispatcher(env.db, env.engine, 0.01), env.herdr, b"s" * 32)
    with TestClient(app, client=("127.0.0.1", 5000)) as client:
        yield client, env


def inputs(text, action):
    forms = re.findall(r'<form\b[^>]*action="' + re.escape(action) + r'"[^>]*>(.*?)</form>', text, re.S)
    assert len(forms) == 1
    fields = dict((name, html.unescape(value)) for name, value in re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', forms[0]))
    if 'name="logins"' in forms[0] and "logins" not in fields:
        fields["logins"] = html.unescape(re.search(r'<textarea[^>]*name="logins"[^>]*>(.*?)</textarea>', forms[0], re.S).group(1))
    return fields


def preview(client, text="ok@example.com\nnew@example.com", headers=H):
    page = client.get("/settings/access", headers=headers)
    assert page.status_code == 200
    data = inputs(page.text, "/settings/access/preview")
    data["logins"] = text
    result = client.post("/settings/access/preview", headers={**headers, "origin": "https://h.example:9443"}, data=data)
    return result, data


def test_settings_link_and_get_preview_have_no_policy_effect(access_client):
    c, env = access_client
    assert 'href="/settings/access"' in c.get("/settings", headers=H).text
    page, data = preview(c)
    assert page.status_code == 200 and "Lista completa resultante" in page.text
    assert "new@example.com" in page.text and "Cancelar sin guardar" in page.text
    assert env.db.one("SELECT * FROM settings WHERE key=?", (SETTING,)) is None
    assert c.get("/settings/access", headers={**H, "tailscale-user-login": "new@example.com"}).status_code == 403


def test_confirmed_save_effective_on_next_request_and_double_post_is_safe(access_client):
    c, env = access_client
    page, _ = preview(c)
    data = {**inputs(page.text, "/settings/access/save"), "confirm": "1"}
    headers = {**H, "origin": "https://h.example:9443"}
    first = c.post("/settings/access/save", headers=headers, data=data, follow_redirects=False)
    second = c.post("/settings/access/save", headers=headers, data=data, follow_redirects=False)
    assert first.status_code == second.status_code == 303
    assert c.get("/settings/access", headers={**H, "tailscale-user-login": "new@example.com"}).status_code == 200
    assert len(env.db.rows("SELECT * FROM events WHERE kind='web_access.changed'")) == 1
    assert env.db.jobs() == [] and env.herdr.prompts == []


@pytest.mark.parametrize("patch", [{"tailscale-user-login": "not-allowed@example.com"},
    {"host": "127.0.0.1:47613"}, {"origin": "https://evil.example"}, {"sec-fetch-site": "cross-site"}])
def test_guard_preserved_for_preview_and_save(access_client, patch):
    c, env = access_client
    page, original = preview(c)
    save_data = {**inputs(page.text, "/settings/access/save"), "confirm": "1"}
    for path, data in (("/settings/access/preview", original), ("/settings/access/save", save_data)):
        result = c.post(path, headers={**H, "origin": "https://h.example:9443", **patch}, data=data)
        assert result.status_code == 403
    assert env.db.one("SELECT * FROM settings WHERE key=?", (SETTING,)) is None


@pytest.mark.parametrize("tamper", ["csrf", "confirmation", "logins", "confirm", "duplicate", "extra"])
def test_save_rejects_forged_or_unconfirmed_payload(access_client, tamper):
    c, env = access_client
    page, _ = preview(c)
    data = {**inputs(page.text, "/settings/access/save"), "confirm": "1"}
    if tamper == "duplicate":
        data["revision"] = [data["revision"], data["revision"]]
    elif tamper == "extra":
        data["unexpected"] = "x"
    else:
        data[tamper] += "forged"
    result = c.post("/settings/access/save", headers={**H, "origin": "https://h.example:9443"}, data=data)
    assert result.status_code in (400, 403)
    assert env.db.one("SELECT * FROM settings WHERE key=?", (SETTING,)) is None


def test_stale_preview_preserves_unsaved_draft_and_revision(access_client):
    c, env = access_client
    first, data1 = preview(c)
    second, data2 = preview(c, "ok@example.com\nsecond@example.com")
    c.post("/settings/access/save", headers={**H, "origin": "https://h.example:9443"},
           data={**inputs(first.text, "/settings/access/save"), "confirm": "1"})
    result = c.post("/settings/access/save", headers={**H, "origin": "https://h.example:9443"},
                    data={**inputs(second.text, "/settings/access/save"), "confirm": "1"})
    assert result.status_code == 409
    assert "second@example.com" in inputs(result.text, "/settings/access/preview")["logins"]
    assert inputs(result.text, "/settings/access/preview")["revision"] == "0"
    assert len(env.db.rows("SELECT * FROM events WHERE kind='web_access.changed'")) == 1


def test_no_self_exclusion_empty_list_or_html_injection(access_client):
    c, env = access_client
    for text in ("new@example.com", "", '<script>alert(1)</script>@example.com'):
        result, _ = preview(c, text)
        assert result.status_code == 400
        assert "<script>alert(1)</script>" not in result.text
    assert env.db.one("SELECT * FROM settings WHERE key=?", (SETTING,)) is None


def test_corrupt_policy_fails_closed_even_for_bootstrap_but_health_is_minimal(access_client):
    c, env = access_client
    env.db.conn().execute("INSERT INTO settings(key,value) VALUES (?,?)", (SETTING, "bad"))
    assert c.get("/settings/access", headers=H).status_code == 503
    assert c.get("/", headers=H).status_code == 503
    assert c.get("/healthz").json() == {"ok": True}


def test_nonloopback_cannot_read_or_mutate_policy(env):
    app = create_app(env.cfg, env.db, Dispatcher(env.db, env.engine, 0.01), env.herdr, b"s" * 32)
    with TestClient(app, client=("100.100.0.1", 1000)) as c:
        assert c.get("/settings/access", headers=H).status_code == 403
        assert c.post("/settings/access/preview", headers={**H,"origin":"https://h.example:9443"},data={}).status_code == 403




def test_revoked_operator_next_request_denied_jobs_and_config_preserved(access_client):
    c, env = access_client
    original_cfg = env.cfg.allowed_logins
    jid, _ = env.db.create_job(dedup_key="retained_job_key_001",project_id="demo",agent_id="a1",
                              title="retained",instructions="inert",criteria=["keep"],created_by="ok@example.com")
    retained = dict(env.db.job(jid))
    page, _ = preview(c)
    c.post("/settings/access/save",headers={**H,"origin":"https://h.example:9443"},
           data={**inputs(page.text,"/settings/access/save"),"confirm":"1"})
    new_headers = {**H,"tailscale-user-login":"new@example.com"}
    page, _ = preview(c,"new@example.com",headers=new_headers)
    result=c.post("/settings/access/save",headers={**new_headers,"origin":"https://h.example:9443"},
                  data={**inputs(page.text,"/settings/access/save"),"confirm":"1"})
    assert result.status_code == 200
    assert c.get("/",headers=H).status_code == 403
    assert c.get("/settings/access",headers=new_headers).status_code == 200
    assert dict(env.db.job(jid)) == retained and env.cfg.allowed_logins == original_cfg
    assert env.herdr.prompts == []
