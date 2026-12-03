"""Settings navigation and contextual editors on synthetic persisted state."""

import re

import pytest
from starlette.testclient import TestClient

from orchestrator.bridge_manager import BridgeManager
from orchestrator.remote_machines import RemoteMachineManager
from orchestrator.web import create_app
from test_agent_inbox import inbox
from test_orchestrator import env  # noqa: F401
from test_remote_git_settings import form
from test_remote_machines import FakeBridge
from test_review_http_independent import H, token
from test_workspace import InertDispatcher


@pytest.fixture
def settings(env):
    box = inbox(env)
    transport = FakeBridge()
    transport.backend = "codex"
    machines = RemoteMachineManager(box.cfg, transport=transport, secret_provider=lambda mid: b"x" * 32,
                                    clock=lambda: 1_900_000_000)
    machine = machines.register({"id": "vm-work", "label": "VM Trabajo", "address": "test.tail123.ts.net",
                                 "projects": ["sampleproject"], "agents": {"sampleproject": ["worker"]}},
                                "register-key-vm-work", "tester")
    machines.verify(machine["id"], machine["revision"], "tester", "verify-key-vm-work")
    bridges = BridgeManager(env.db, box.cfg, remotes=machines)
    dispatcher = InertDispatcher()
    app = create_app(box.cfg, env.db, dispatcher, env.herdr, b"q" * 32, inbox=box, remotes=machines, bridges=bridges)
    with TestClient(app, client=("127.0.0.1", 5000)) as client:
        yield client, transport, bridges, dispatcher


def test_portal_contains_all_areas_and_providers_without_effects(settings, env):
    c, transport, _, dispatcher = settings
    before = list(env.db.conn().iterdump()), len(transport.calls)
    home = c.get("/settings", headers=H)
    assert home.status_code == 200 and "<h1>Ajustes</h1>" in home.text
    for path in ("/settings/models", "/settings/projects", "/settings/machines", "/settings/system"):
        assert f'href="{path}"' in home.text
        assert c.get(path, headers=H).status_code == 200
    assert c.get("/settings/projects?project=absent", headers=H).status_code == 404
    assert c.get("/settings/system").status_code == 403
    assert c.get("/settings?edit=jev", headers=H, follow_redirects=False).headers["location"] == "/settings/models?edit=jev"
    model = c.get("/settings/models", headers=H).text
    assert "<details" not in model[model.index('id="model-catalog"'):model.index("Perfiles activos")]
    for label in ("Google Gemini (generativo)", "Google Gemini Decisions", "Anthropic", "Mistral", "Groq",
                  "OpenAI", "OpenRouter", "Ollama", "vLLM", "TypeSafe Jev", "LiteLLM"):
        assert label in model
    assert before == (list(env.db.conn().iterdump()), len(transport.calls))
    assert not dispatcher.wakes and not env.herdr.prompts


@pytest.mark.parametrize("choice,provider,mode,model", [
    ("gemini", "gemini", "completion", "synthetic-gemini"),
    ("google_decisions", "google_decisions", "systemone", "gemini-decision-1"),
    ("anthropic", "litellm", "completion", "anthropic/synthetic"),
    ("mistral", "litellm", "completion", "mistral/synthetic"),
    ("groq", "litellm", "completion", "groq/synthetic"),
])
def test_catalog_prefills_editor_and_persists_profile_without_using_key(settings, choice, provider, mode, model):
    c, transport, _, dispatcher = settings
    n = len(transport.calls)
    page = c.get("/settings/models?provider=" + choice, headers=H)
    assert page.status_code == 200
    assert re.search(r'<details[^>]+id="profile-form"[^>]+open', page.text)
    assert 'value="' + provider + '" selected' in page.text and 'value="' + mode + '" selected' in page.text
    assert 'name="timeout_s" min="1" max="60" value="30"' in page.text
    bounds = 'min="1" value=""' if mode=="completion" else 'min="128" max="4096" value="2000"'
    assert f'name="max_tokens" {bounds}' in page.text
    secret = "fixture-key-do-not-echo"
    result = c.post("/settings/models", headers=H, data={
        "id": "fixture", "label": "Perfil de prueba", "revision": "0", "csrf": token(page.text),
        "provider": provider, "mode": mode, "model": model, "api_key": secret,
    })
    assert result.status_code == 200 and "Perfil guardado" in result.text
    assert "Perfil de prueba" in result.text and secret not in result.text
    assert len(transport.calls) == n and not dispatcher.wakes


def test_projects_link_to_exact_remote_registration_and_scope_provenance(settings):
    c, transport, _, _ = settings
    before = len(transport.calls)
    page = c.get("/settings/projects?project=sampleproject", headers=H)
    assert page.status_code == 200
    assert "<small>VM Trabajo</small>" in page.text and "123abc-thread" in page.text
    assert "/machines/vm-work?project=sampleproject#machine-scope" in page.text
    assert "Capacidades del puente" in page.text and "Sin comprobación del agente" in page.text
    detail = c.get("/machines/vm-work?project=sampleproject", headers=H).text
    assert 'id="machine-scope"' in detail and "Ya autorizados en esta máquina" in detail
    assert "Conocidos por AIO" in detail and "Sin capacidades observadas en esta máquina" in detail
    assert "/settings/projects?project=sampleproject" in detail
    new = c.get("/machines", headers=H).text.split('id="new-machine"', 1)[1]
    assert 'name="projects" value="demo"' in new
    assert 'name="projects" value="demo" checked' not in new
    fields = detail.split('action="/machines/vm-work/scope?project=sampleproject"', 1)[1].split('</form>', 1)[0]
    scope = dict(re.findall(r'name="(csrf|revision|request_key)" value="([^"]+)"', fields))
    saved = c.post("/machines/vm-work/scope?project=sampleproject", headers=H, follow_redirects=False,
                   data={**scope, "projects": "sampleproject", "agents__sampleproject": "worker"})
    assert saved.status_code == 303
    assert saved.headers["location"] == "/machines/vm-work?project=sampleproject#machine-scope"
    assert len(transport.calls) == before


def test_both_intervals_keep_their_project_and_update_separately(settings, env):
    c, transport, manager, dispatcher = settings
    raw = {"project_id": "demo", "path": str(env.proj), "remote": "origin",
           "remote_url": "https://github.com/owner/private.git", "branch": "coordination/requests",
           "control_path": "requests.json", "results_branch": "work/results", "results_dir": "results",
           "machine_id": "vm-work", "agent_id": "worker", "thread_id": "123abc-thread",
           "baseline_commit": "a" * 40, "scope": "application_tests", "poll_seconds": "80", "stop_path": ""}
    assert c.post("/bridges/git/new", headers=H, data={**form(c), **raw, "confirm_scope": "yes"}).status_code == 200
    page = c.get("/settings/projects?project=demo", headers=H).text
    assert "80 s · Valor guardado en el puente" in page and "60 s · Configuración del servidor" in page
    assert "/bridges?project=demo#git-interval-demo" in page
    assert "/inbox?project=demo&amp;source=read1#inbox-sources" in page
    editor = c.get("/bridges?project=demo", headers=H).text
    current = manager.view()[0]
    post = c.post("/bridges/demo/action?from=settings", headers=H, follow_redirects=False,
                  data={"csrf": token(editor), "revision": current["revision"], "fingerprint": current["fingerprint"],
                        "action": "interval", "poll_seconds": "90"})
    assert post.status_code == 303 and post.headers["location"] == "/bridges?project=demo&notice=saved#git-interval-demo"
    returns = c.get("/inbox?project=demo&source=read1", headers=H).text
    assert 'id="inbox-sources" open' in returns
    revision = re.search(r'name="interval_revision" value="([0-9a-f]+)"', returns)[1]
    saved = c.post("/inbox/read1/interval?from=settings", headers=H, follow_redirects=False,
                   data={"csrf": token(returns), "interval_revision": revision,
                         "action": "save", "refresh_interval_s": "120"})
    assert saved.status_code == 303 and "project=demo" in saved.headers["location"]
    assert "source=read1" in saved.headers["location"]
    page = c.get("/settings/projects?project=demo", headers=H).text
    assert "90 s · Valor guardado en el puente" in page and "120 s · Ajuste web" in page
    assert not env.db.jobs() and not dispatcher.wakes and not env.herdr.prompts and len(transport.calls) == 1
