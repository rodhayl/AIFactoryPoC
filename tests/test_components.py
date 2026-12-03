"""Shared GUI primitives on the actual pages, including forms with dynamic decisions."""
from __future__ import annotations

import json
from html.parser import HTMLParser
from pathlib import Path

import pytest

from orchestrator.config import Project
from test_orchestrator import env  # noqa: F401
from test_workspace import HDR, accepted, client, job, schedule


class DOM(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.components, self.headings, self.forms, self.regions, self.styles = [], 0, [], [], []
        self.form = None
        self.feed(html)

    def handle_starttag(self, tag, attributes):
        a = dict(attributes)
        if a.get("data-component"):
            self.components.append(a["data-component"])
        self.headings += tag == "h1"
        if tag == "link" and a.get("rel") == "stylesheet":
            self.styles.append(a["href"])
        if a.get("role") == "region":
            self.regions.append(a)
        if tag == "form":
            assert self.form is None, "Nested forms are invalid"
            self.form = {"attrs": a, "inputs": []}
            self.forms.append(self.form)
        elif self.form is not None and tag in ("input", "textarea", "select", "button"):
            self.form["inputs"].append(a)

    def handle_endtag(self, tag):
        if tag == "form":
            self.form = None


@pytest.fixture()
def pages(env):
    s = schedule(env, kind="once")
    done = job(env, "done", status="succeeded", result_json=accepted())
    decision = job(env, "decision", status="needs_decision", decision_json=json.dumps({
        "kind": "no_result", "question": "Review", "interrupt_id": "fixture",
        "choices": ["keep_waiting", "mark_failed"]}))
    env.cfg.projects["control"] = Project("control", "Control fixture", env.proj, "control", env.proj / "missing-state.json")
    return ["/", "/tasks", "/tasks?view=list", "/tasks?view=agenda", "/agenda", "/projects", "/agents",
            "/evidence", "/operation", "/evolution", "/jobs/new", "/schedules", "/schedules/new",
            f"/tasks/{done['task_id']}", f"/jobs/{done['id']}", f"/jobs/{decision['id']}",
            f"/schedules/{s['id']}", f"/schedules/{s['id']}/edit", "/projects/control/control",
            "/tasks?view=invalid"]


def test_every_page_uses_the_shared_heading_panel_and_styles(env, pages):
    c, _ = client(env)
    for path in pages:
        response = c.get(path, headers=HDR)
        assert response.status_code == (400 if path.endswith("invalid") else 200), path
        dom = DOM(response.text)
        assert dom.headings == 1, path
        assert dom.components.count("page-heading") == 1, path
        # Board columns are domain components; other pages present shared panels.
        if path != "/tasks":
            assert "panel" in dom.components, path
        assert dom.styles == ["/static/ui.css", "/static/app.css"], path
        for region in dom.regions:
            assert region.get("aria-label") not in (None, "", "Tabla de datos"), path
            assert region.get("tabindex") == "0", path
        for form in dom.forms:
            if form["attrs"].get("method") == "post":
                csrf = [i for i in form["inputs"] if i.get("name") == "csrf"]
                assert len(csrf) == 1 and csrf[0].get("value"), (path, form)


def test_decision_choices_do_not_shadow_component_namespace(env):
    j = job(env, "choice", status="needs_decision", decision_json=json.dumps({
        "kind": "uncertain_send", "question": "Reconcile", "interrupt_id": "fixture",
        "choices": ["recheck", "confirm_sent", "resend", "cancel"]}))
    c, dispatcher = client(env)
    response = c.get(f"/jobs/{j['id']}", headers=HDR)
    assert response.status_code == 200
    forms = [f for f in DOM(response.text).forms if f["attrs"].get("action", "").endswith("/decide")]
    # A retained pre-upgrade cancel choice does not authorize cancellation of
    # an uncertain send (test_uncertain_cancel_recovery covers the server guard).
    assert len(forms) == 3
    assert {next(i["value"] for i in f["inputs"] if i.get("name") == "choice") for f in forms} == {
        "recheck", "confirm_sent", "resend"}
    assert 'value="cancel"' not in response.text
    assert all(any(i.get("name") == "csrf" and i.get("value") for i in f["inputs"]) for f in forms)
    assert dispatcher.wakes == 0 and dispatcher.launches == []


def test_shared_assets_are_local_and_protected(env):
    c, _ = client(env)
    for path in ("/static/ui.css", "/static/app.css", "/static/app.js"):
        response = c.get(path, headers=HDR)
        assert response.status_code == 200
        assert "default-src 'none'" in response.headers["content-security-policy"]
        assert c.get(path, headers={**HDR, "tailscale-user-login": "unknown@example.com"}).status_code == 403
    css = c.get("/static/ui.css", headers=HDR).text
    assert "--acc:" in css and ".card{" in css and ".table-scroll{" in css
    assert "button,.button{" in css and ".eyebrow{" in css and "summary:focus-visible" in css
    assert "@import" not in css and "http" not in css


def test_primitives_are_defined_once_and_all_entry_templates_consume_them():
    root = Path(__file__).parents[1] / "orchestrator" / "templates"
    for p in root.glob("*.html"):
        if p.name in ("_components.html", "base.html"):
            continue
        text = p.read_text()
        # These hosts embed independently tested, maintained fragments. They
        # extend the shared shell but do not own the fragment's heading/forms.
        if p.name in {"central_maintenance.html", "trading_sources.html"}:
            assert any(x in text for x in ('extends "base.html"', "extends 'base.html'"))
            continue
        # Includes inherit the caller's components namespace; they are not pages.
        inherited = {"_control_job_result.html", "_clarification.html", "_control_cycle.html"}
        if p.name not in inherited:
            assert "import '_components.html' as components with context" in text, p.name
        repeated_primitives = ['<section class="card', '<table>']
        # CONTROL's native CAS/error forms have their own HTTP/DOM contracts in
        # test_control_cycle_ui; do not impose a later macro migration on them.
        if p.name not in {"control_cycle_error.html", "_control_cycle.html"}:
            repeated_primitives += ['<label', '<input type="hidden" name="csrf"']
        for repeated in repeated_primitives:
            assert repeated not in text, (p.name, repeated)
        if not p.name.startswith("_"):  # Reusable partials are not entry pages.
            assert "components.page_heading(" in text, p.name
