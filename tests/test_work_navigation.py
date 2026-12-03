"""Cross-screen journeys using disposable records and inert transports."""

import re

from starlette.testclient import TestClient

from orchestrator import history_resolution
from orchestrator.remote_machines import RemoteMachineManager
from orchestrator.web import create_app
from test_clarification_central import ANSWER, ClarificationBridge, calls, setup as clarification
from test_history_resolution import proposal
from test_local_acceptance import new, success
from test_orchestrator import env  # noqa: F401
from test_remote_web import fields
from test_workspace import HDR, InertDispatcher, client, job, schedule


def test_attention_counts_link_to_exact_kind_and_execution_count(env):
    c, _ = client(env)
    queued = job(env, "queued-one")
    job(env, "queued-two", task_id=queued["task_id"])
    job(env, "running", status="running")
    job(env, "uncertain", status="uncertain")
    jid = new(env.db)
    success(env.db, jid)
    home = c.get("/?project=demo", headers=HDR).text
    assert "execution=queued" in home and "kind=review" in home
    queue = c.get("/tasks?project=demo&execution=queued", headers=HDR).text
    assert len(re.findall('data-execution-id=', queue)) == 2 and "2 ejecuciones" in queue
    review = c.get("/attention?project=demo&kind=review", headers=HDR).text
    assert review.count('article class="attention-row') == 1
    assert f"/jobs/{jid}#local-acceptance" in review
    assert "No sabemos si el agente recibió el envío" not in review


def test_scoped_task_list_and_attention_are_paginated_and_preserve_filters(env):
    c, _ = client(env)
    for i in range(28):
        job(env, "work-" + str(i), title="Fixture scoped " + str(i), status="failed")
    job(env, "outside", project="other", title="Outside project")
    base = "/tasks?project=demo&agent=a1&state=blocked"
    first = c.get(base, headers=HDR).text
    assert first.count('data-task-id=') == 25 and 'Página 1 de 2' in first and 'Outside project' not in first
    assert 'state=blocked&amp;view=agenda' in first
    assert c.get(base + "&page=2", headers=HDR).text.count('data-task-id=') == 3
    issues = c.get("/attention?project=demo&kind=issue", headers=HDR).text
    assert issues.count('article class="attention-row') == 25 and 'Página 1 de 2' in issues
    assert "No hay proyectos" in c.get("/projects?q=not-a-match", headers=HDR).text
    assert 'data-project-id="demo"' in c.get("/projects?q=demo", headers=HDR).text


def test_uncertain_execution_and_historical_resolution_keep_original_links(env):
    c, dispatch = client(env)
    existing = job(env, "uncertain", status="uncertain", title="Original uncertain")
    record = proposal(env)
    history_resolution.register(env.db, record, by="operator")
    original = record["original"]["job_id"]
    before = list(env.db.conn().iterdump())
    p = c.get("/projects/demo", headers=HDR).text
    assert "/jobs/" + existing["id"] in p and "No sabemos si el agente recibió el envío" in p
    detail = c.get("/jobs/" + existing["id"], headers=HDR).text
    assert 'id="ticket-summary"' in detail and "Concilia el envío antes de repetirlo" in detail
    work = c.get("/tasks?state=history", headers=HDR).text
    assert f"/jobs/{original}#history-resolution" in work and "Fallo resuelto después" in work
    history = c.get("/jobs/" + original, headers=HDR).text
    assert "El estado técnico original sigue siendo fallido" in history and "resolución documentada" in history
    assert list(env.db.conn().iterdump()) == before and not dispatch.wakes and not env.herdr.prompts


def test_question_from_overview_and_project_can_be_answered_once_on_direct_ticket(env):
    m = RemoteMachineManager(env.cfg, transport=ClarificationBridge(), secret_provider=lambda _: b"x"*32,
                             clock=lambda: 1000)
    j = clarification(m)
    c = TestClient(create_app(env.cfg, env.db, InertDispatcher(), env.herdr, b"q"*32, remotes=m),
                   client=("127.0.0.1", 5000))
    link = f"/machines/machine/jobs/{j['id']}"
    for path in ("/attention?kind=question&project=demo", "/projects/demo"):
        page = c.get(path, headers=HDR).text
        assert link + "#ticket-question" in page and "Responder a la pregunta" in page
    ticket = c.get(link, headers=HDR)
    assert ticket.status_code == 200 and 'id="ticket-question"' in ticket.text
    assert ticket.text.index('id="ticket-question"') < ticket.text.index('id="ticket-result"')
    data = {**fields(ticket, "/answer-clarification?detail=1"), "answer_text": ANSWER, "confirm_factual": "yes"}
    url = link + "/answer-clarification?detail=1"
    assert c.post(url, headers=HDR, data={**data, "csrf": "bad"}).status_code == 403
    for _ in range(2):
        response = c.post(url, headers=HDR, data=data, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == link
    assert len(calls(m)) == 1
    assert "Respuesta disponible" in c.get(link, headers=HDR).text
    assert not env.herdr.prompts


def test_recurring_project_surfaces_schedule_and_last_result_independently(env):
    c, _ = client(env)
    s = schedule(env)
    j = job(env, "last", task_id=s["task_id"], status="succeeded")
    env.db.update_job(j["id"], finished_at=1000.0, result_json='{"ok":true}')
    project = c.get("/projects/demo", headers=HDR).text
    assert "Próxima programación" in project and "/schedules/" + s["id"] in project
    assert "Última ejecución con resultado" in project and "/jobs/" + j["id"] in project
    task = c.get("/tasks/" + s["task_id"], headers=HDR).text
    assert "Un resultado correcto no cierra esta tarea recurrente" in task
    assert "/schedules/" + s["id"] in task and "/jobs/" + j["id"] in task
