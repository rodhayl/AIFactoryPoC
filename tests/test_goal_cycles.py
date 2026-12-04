"""Controlled native transport, real goal queue, Git commits, reference tests and SQLite."""
import hashlib
import json
from dataclasses import replace
from pathlib import Path
import pytest

from orchestrator import goal_cycles as cycle
from orchestrator.goal_runtime import Runtime
from orchestrator.goals import GoalError, digest
from orchestrator.goal_git import sha
from test_native_executor_independent import native_queue, one_criterion_turn, THREAD
from test_orchestrator import env
from test_supervised_goals import run, write

FILES = Path(__file__).parent/"fixtures"/"goal_cycles"
PLAN = [
    dict(id="T1", title="Reservas", instructions="Implementa el esquema de reservas.", after=[],
         criteria=[dict(kind="git_text", label="Índice para filas activas", path="booking.sql", text="WHERE active = 1")]),
    dict(id="T2", title="Uso", instructions="Documenta la cancelación en usage.txt.", after=["T1"],
         criteria=[dict(kind="git_text", label="Indica cómo liberar el hueco", path="usage.txt", text="cancelar")]),
]


@pytest.fixture
def pilot(native_queue, monkeypatch):
    try:
        cycle.sandbox_probe()
    except GoalError as exc:
        pytest.skip(str(exc))
    x = native_queue
    x.m.git_execution_test = None
    repo = Path(x.m.local_bridge.config.project_path)
    for k in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(k, "2024-01-01T00:00:00+00:00")
    for key in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(key + "_NAME", "Operator")
        monkeypatch.setenv(key + "_EMAIL", "fixture@example.invalid")
    run(repo, "init", "-q", "-b", "integration")
    run(repo, "config", "user.name", "Operator")
    run(repo, "config", "user.email", "fixture@example.invalid")
    program = (FILES/"verify_booking.py").read_bytes()
    (repo/"reference.py").write_bytes(program)
    (repo/"booking.sql").write_text("-- baseline\n")
    (repo/"usage.txt").write_text("Uso\n")
    run(repo, "add", "booking.sql","usage.txt","reference.py")
    run(repo, "commit", "-qm", "Synthetic baseline")
    run(repo, "switch", "-qc", "work/bookings")
    profile = dict(project="aio", test="reference.py", sha256=hashlib.sha256(program).hexdigest(),
                   inputs=["booking.sql","usage.txt"], cases=["solo_una_confirmacion","cancelar_libera_hueco"])
    x.cfg = x.m.cfg = replace(x.cfg, goal_cycle_tests=cycle.profiles([profile]))
    x.rt = Runtime(x.cfg, x.db, None, x.m, call=lambda *args: {"tasks":PLAN})
    auth = dict(destination="", owner="", channel="", human=True, work_branch="work/bookings",
                allowed_paths=profile["inputs"])
    x.g = x.rt.goals.draft(key="synthetic-booking-cycle",p="aio",objective="Reservar y cancelar un hueco",
             scope="Sólo booking.sql y usage.txt",pid="planner",pr=1,machine=x.m.local_bridge.config.machine_id,agent="codex",
             session=THREAD,by="ok@example.com",authority=auth)
    x.rt.tick()
    x.q = x.rt.goals.get(x.g)
    x.form = dict(cycle_writer=cycle.writer_identity(x.m.local_bridge), cycle_minutes="60",cycle_profile=digest(profile),cycle_cost="uncapped")
    x.policy = cycle.approved(x.rt,x.q,PLAN,x.form)
    x.policy.pop("commit_owner")  # Existing approvals retain the declared-commit contract.
    x.repo = repo
    return x


def approve(x):
    x.rt.goals.approve(x.g,x.q["revision"],cycle=x.policy)
    x.rt.tick()


def dispatch(x):
    jid = x.db.reserve_next()
    assert jid
    x.m.dispatch_queued(jid)
    assert x.db.job(jid)["attempts"] == 1
    return jid


def finish(x, jid, head):
    turn = one_criterion_turn()
    body = json.loads(turn["items"][0]["item"]["text"])
    body["summary"] = "Commit entregado " + head
    turn["items"][0]["item"]["text"] = json.dumps(body)
    turn["id"] = x.rpc.start_value["turn"]["id"]
    turn["items"][0]["turnId"] = turn["id"]
    x.rpc.turn_value = turn
    remote = x.m.queued_remote_job(x.m.local_bridge.config.machine_id,jid)
    x.m.refresh_job(x.m.local_bridge.config.machine_id,remote["id"],"operator")
    assert x.m._closures().get(remote["id"])["acceptance"] == "NOT_REVIEWED"
    assert x.db.job(jid)["status"] == "succeeded"


def items(x):
    return x.rt.goals.items(x.g)


def test_booking_correction_and_one_dependent(pilot,tmp_path,monkeypatch,env):
    x = pilot
    revisions = []
    start = x.rpc.start

    def implement(thread, cwd, prompt, schema, **options):
        reply = start(thread, cwd, prompt, schema, **options)
        if "Prueba pendiente: cancelar_libera_hueco" in prompt:
            assert "Corrige únicamente" in prompt
            filename, content = "booking.sql", (FILES / "booking-fixed.sql").read_text()
        elif "Implementa el esquema" in prompt:
            filename, content = "booking.sql", (FILES / "booking-first.sql").read_text()
        else:
            assert "Documenta la cancelación" in prompt
            filename, content = "usage.txt", "Para liberar el hueco hay que cancelar.\n"
        # Only the disposable writer checkout is visible to the simulated executor.
        import subprocess
        command = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--cap-drop", "ALL",
                   "--clearenv", "--setenv", "PATH", "/usr/bin", "--ro-bind", "/usr", "/usr",
                   "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                   "--symlink", "usr/bin", "/bin", "--dev", "/dev", "--tmpfs", "/tmp",
                   "--setenv", "GIT_AUTHOR_DATE", "2024-01-01T00:00:00+00:00",
                   "--setenv", "GIT_COMMITTER_DATE", "2024-01-01T00:00:00+00:00",
                   "--bind", str(cwd), "/work", "--chdir", "/work", "--", "/bin/sh", "-ec",
                   'cat > "$1" && git -c core.hooksPath=/dev/null add -- "$1" && '
                   'git -c core.hooksPath=/dev/null commit -qm "$1" && git rev-parse HEAD', "writer", filename]
        result = subprocess.run(command, input=content, capture_output=True, text=True, check=True, timeout=15)
        revisions.append(result.stdout.strip())
        return reply

    monkeypatch.setattr(x.rpc, "start", implement)
    approve(x)
    first = dispatch(x)
    bad = revisions[0]
    finish(x,first,bad)
    x.rt.tick()
    assert items(x)[0]["state"] == "followup" and not items(x)[1]["job"]
    x.rt.tick()
    x.rpc.start_value["turn"]["id"] = "turn-correction"
    second = dispatch(x)
    assert "Prueba pendiente: cancelar_libera_hueco" in x.db.job(second)["instructions"]
    fixed = revisions[1]
    finish(x,second,fixed)
    x.rt = Runtime(x.cfg,x.db,None,x.m)
    x.rt.tick()
    x.rpc.start_value["turn"]["id"] = "turn-documentation"
    last = dispatch(x)
    final = revisions[2]
    finish(x,last,final)
    x.rt.tick()
    x.rt.tick()
    assert x.rt.goals.get(x.g)["state"] == "ready_review"
    assert [i["attempt"] for i in items(x)] == [2,1] and len(x.rpc.starts) == 3
    assert cycle.remaining(x.db,x.g) == 1 and not x.db.reserve_next()
    assert {row["state"] for row in x.db.rows("SELECT state FROM goal_deliveries WHERE goal=?",(x.g,))} == {"not_required"}
    checks = [json.loads(e[0]) for e in x.db.rows("SELECT message FROM events WHERE kind=? ORDER BY id", (cycle.CHECK_EVENT,))]
    assert [c["head"] for c in checks] == revisions
    assert [c["cases"] for c in checks] == [dict(solo_una_confirmacion=True,cancelar_libera_hueco=v) for v in (False,True,True)]
    assert len({c["receipt"] for c in checks}) == 3
    from starlette.testclient import TestClient
    from orchestrator.web import create_app
    from test_workspace import HDR, InertDispatcher
    app = create_app(x.cfg, x.db, InertDispatcher(), env.herdr, b"x"*32, remotes=x.m)
    with TestClient(app, client=("127.0.0.1",4099)) as client:
        detail = client.get("/goals/" + x.g, headers=HDR)
        assert detail.status_code == 200 and "Listo para revisión" in detail.text
        assert all(commit in detail.text for commit in revisions)
        assert "cancelar_libera_hueco FAIL" in detail.text and "cancelar_libera_hueco PASS" in detail.text
        assert "Aceptar el resultado revisado" in detail.text
        assert x.rt.goals.get(x.g)["state"] == "ready_review" and len(x.rpc.starts) == 3
    from scripts.prepare_goal_integration import prepare
    primary = sha(x.repo,"integration")
    # Advance the destination independently before preparing the combined check.
    target = tmp_path/"destination"
    run(x.repo,"worktree","add",str(target),"integration")
    current = write(target,"unrelated.txt","Independent change")
    result = prepare(x.repo,tmp_path/"combined","integration",current,[fixed,final])
    assert primary != current and result["state"] == "ready_for_combined_check"
    assert all(cycle.run_test(x.repo,result["candidate"],x.policy).values())
    assert sha(x.repo,"integration") == current
    print("booking revisions",bad,fixed,final,"destination",current,"combined",result["candidate"])
    run(x.repo, "worktree", "remove", str(tmp_path / "combined"))
    run(x.repo, "worktree", "remove", str(target))


def test_missing_commit_recovers_same_terminal_receipt(pilot,tmp_path):
    x = pilot
    approve(x)
    first = dispatch(x)
    offline = tmp_path / "returned"
    run(x.repo, "clone", "-q", "--no-local", str(x.repo), str(offline))
    fixed = write(offline, "booking.sql", (FILES / "booking-fixed.sql").read_text())
    finish(x, first, fixed)
    x.rt.tick()
    assert items(x)[0]["state"] == "running" and "SHA" in items(x)[0]["note"]
    assert len(x.rpc.starts) == 1 and not x.db.reserve_next()
    run(x.repo, "fetch", "-q", str(offline), "HEAD")
    run(x.repo, "merge", "--ff-only", "FETCH_HEAD")
    x.rt = Runtime(x.cfg, x.db, None, x.m)
    x.rt.tick()
    assert items(x)[0]["state"] == "verified" and items(x)[0]["job"] == first
    assert items(x)[0]["attempt"] == 1 and len(x.rpc.starts) == 1


def test_repeated_failure_stops_after_restart(pilot):
    x = pilot
    approve(x)
    for i in range(2):
        x.rpc.start_value["turn"]["id"] = "turn-" + str(i)
        job = dispatch(x)
        bad = write(x.repo, "booking.sql", (FILES / "booking-first.sql").read_text() + "\n" * i)
        finish(x, job, bad)
        x.rt.tick()
        x.rt.tick()
    x.rt = Runtime(x.cfg,x.db,None,x.m)
    x.rt.tick()
    assert "sin avance" in cycle.stopped(x.db, x.g)
    assert [i["attempt"] for i in items(x)] == [2,0]
    assert not x.db.reserve_next()


@pytest.mark.parametrize("reason", ["STOP", "plazo", "desactivado", "pausa", "rama"])
def test_fence_after_queue_reservation(pilot,reason,monkeypatch):
    x = pilot
    approve(x)
    job = x.db.reserve_next()
    assert job
    if reason == "STOP":
        with x.db.tx():
            cycle.stop(x.db,x.g,"STOP")
    elif reason == "plazo":
        from types import SimpleNamespace
        monkeypatch.setattr(cycle,"time",SimpleNamespace(time=lambda: x.policy["deadline"]+1))
    elif reason == "desactivado":
        x.m.cfg = replace(x.cfg, goal_cycle_tests={})
    elif reason == "pausa":
        x.rt.goals.pause(x.g,True)
    else:
        write(x.repo, "usage.txt", "Otra revisión")
    x.m.dispatch_queued(job)
    assert x.db.job(job)["attempts"] == 0 and not x.rpc.starts
    assert x.db.intent(job,"send_prompt")["state"] == "planned"


def test_approval_and_reference_fail_closed(pilot,monkeypatch):
    x = pilot
    with pytest.raises(GoalError,match="monetario"):
        cycle.approved(x.rt,x.q,PLAN,dict(x.form,cycle_cost="required"))
    with pytest.raises(GoalError,match="autorizada"):
        cycle.approved(x.rt,x.q,PLAN,dict(x.form,cycle_profile="stale"))
    monkeypatch.setattr(cycle,"isolated_result", lambda root, **kwargs: None)
    with pytest.raises(GoalError,match="host"):
        cycle.approved(x.rt,x.q,PLAN,x.form)
    head = write(x.repo, "reference.py", "print(True)")
    with pytest.raises(GoalError,match="referencia"):
        cycle.run_test(x.repo,head,x.policy)
    assert not x.db.jobs()


def test_two_corrections_shared_by_cards(pilot):
    x = pilot
    approve(x)
    for n, (file, value) in enumerate([
        ("booking.sql", (FILES / "booking-first.sql").read_text()),
        ("booking.sql", (FILES / "booking-fixed.sql").read_text()),
        ("booking.sql", (FILES / "booking-first.sql").read_text()),
        ("usage.txt", "Para liberar el hueco hay que cancelar.\n"),
    ]):
        x.rpc.start_value["turn"]["id"] = f"budget-{n}"
        job = dispatch(x)
        assert [i["attempt"] for i in items(x)] == [[1,0],[2,0],[2,1],[2,2]][n]
        head = write(x.repo, file, value)
        finish(x, job, head)
        x.rt.tick()
        x.rt.tick()
    assert cycle.remaining(x.db,x.g) == 0
    assert "agotado" in cycle.stopped(x.db,x.g)
    assert not x.db.reserve_next() and len(x.rpc.starts) == 4


def test_same_case_without_cycle_requires_manual_behavioral_checks(pilot):
    x = pilot
    x.rt.goals.approve(x.g,x.q["revision"])
    x.rt.tick()
    evidence = []
    for n,(file,value) in enumerate([
        ("booking.sql", (FILES / "booking-first.sql").read_text()),
        ("booking.sql", (FILES / "booking-fixed.sql").read_text()),
        ("usage.txt", "Para liberar el hueco hay que cancelar.\n"),
    ]):
        x.rpc.start_value["turn"]["id"] = f"baseline-{n}"
        job = dispatch(x)
        head = write(x.repo,file,value)
        # Three explicit operator checks outside the stock goal workflow.
        evidence.append((head,cycle.run_test(x.repo,head,x.policy)))
        finish(x,job,head)
        x.rt.tick()
        x.rt.tick()
    assert [row[1] for row in evidence] == [
        dict(cancelar_libera_hueco=v, solo_una_confirmacion=True) for v in (False,True,True)]
    assert [i["attempt"] for i in items(x)] == [2,1] and len(x.rpc.starts) == 3
    assert x.rt.goals.get(x.g)["state"] == "await_accept"
    assert not x.db.one("SELECT 1 FROM events WHERE kind=?", (cycle.CHECK_EVENT,))
    print("baseline revisions", *(h for h,_ in evidence))


def test_uncertain_original_does_not_dispatch_again(pilot):
    x = pilot
    x.rpc.start_error = OSError("fixture: response lost")
    approve(x)
    job = dispatch(x)
    x.rt = Runtime(x.cfg, x.db, None, x.m)
    for _ in range(2):
        x.rt.tick()
        assert not x.db.reserve_next()
    assert x.db.job(job)["status"] == "uncertain" and len(x.rpc.starts) == 1
    assert items(x)[0]["attempt"] == 1 and not items(x)[1]["job"]


def test_operator_approval_readonly_detail_and_stop(pilot,env):
    from html.parser import HTMLParser
    from starlette.testclient import TestClient
    from orchestrator.web import create_app
    from test_workspace import HDR, InertDispatcher

    class Fields(HTMLParser):
        def handle_starttag(self,tag,attrs):
            props = dict(attrs)
            if tag == "input" and props.get("name") == "csrf":
                self.csrf = props["value"]

    x = pilot
    app = create_app(x.cfg,x.db,InertDispatcher(),env.herdr,b"x"*32,remotes=x.m)
    loc = "/goals/" + x.g
    with TestClient(app,client=("127.0.0.1",4099)) as client:
        preview = client.get(loc,headers=HDR)
        assert preview.status_code == 200 and x.policy["sha256"] in preview.text
        fields = Fields()
        fields.feed(preview.text)
        form = dict(x.form,csrf=fields.csrf,revision=x.q["revision"],cycle_enable="1")
        approved = client.post(loc+"/approve",data=form,headers=HDR,follow_redirects=False)
        assert approved.status_code == 303, approved.text
        revision = x.rt.goals.get(x.g)["revision"]
        for _ in range(2):
            detail = client.get(loc,headers=HDR)
            assert detail.status_code == 200 and "2 correcciones disponibles" in detail.text
            assert not x.db.jobs() and not x.rpc.starts
        before = client.get(loc+"/revision",headers=HDR).headers["etag"]
        response = client.post(loc+"/stop-cycle",data=dict(csrf=fields.csrf,revision=revision),
                               headers=HDR,follow_redirects=False)
        assert response.status_code == 303
        assert client.get(loc+"/revision",headers=HDR).headers["etag"] != before
        assert "STOP solicitado" in client.get(loc,headers=HDR).text
        x.rt.tick()
        assert not x.db.jobs()


def test_stop_preserves_late_pass_and_blocks_dependent(pilot):
    x = pilot
    approve(x)
    job = dispatch(x)
    with x.db.tx():
        cycle.stop(x.db,x.g,"STOP")
    fixed = write(x.repo,"booking.sql",(FILES / "booking-fixed.sql").read_text())
    finish(x,job,fixed)
    x.rt = Runtime(x.cfg,x.db,None,x.m)
    x.rt.tick()
    assert items(x)[0]["state"] == "verified" and items(x)[0]["job"] == job
    assert len(x.rpc.starts) == 1 and not items(x)[1]["job"] and not x.db.reserve_next()


def test_unavailable_isolation_fails_closed(monkeypatch):
    monkeypatch.setattr(cycle, "isolated_result", lambda root, **kwargs: None)
    with pytest.raises(GoalError, match="aislada"):
        cycle.sandbox_probe()


def test_out_of_scope_history_cannot_be_hidden_by_revert(pilot):
    x = pilot
    approve(x)
    job = dispatch(x)
    unexpected = write(x.repo, "other.txt", "Fuera del alcance")
    run(x.repo, "revert", "--no-edit", unexpected)
    head = write(x.repo, "booking.sql", (FILES / "booking-fixed.sql").read_text())
    finish(x, job, head)
    x.rt.tick()
    assert "fuera de las rutas" in items(x)[0]["note"]
    assert not x.db.reserve_next() and len(x.rpc.starts) == 1


def test_inconclusive_check_is_bounded_across_restart(pilot,monkeypatch):
    x = pilot
    approve(x)
    job = dispatch(x)
    head = write(x.repo, "booking.sql", (FILES / "booking-fixed.sql").read_text())
    finish(x, job, head)
    calls = []

    def interrupted(*args):
        calls.append(head)
        raise GoalError("Resultado interrumpido")

    monkeypatch.setattr(cycle, "run_test", interrupted)
    for _ in range(3):
        x.rt = Runtime(x.cfg, x.db, None, x.m)
        x.rt.tick()
    assert items(x)[0]["state"] == "stalled"
    assert cycle.stopped(x.db, x.g) == items(x)[0]["note"]
    assert items(x)[0]["job"] == job and not x.db.one("SELECT 1 FROM events WHERE kind=?", (cycle.CHECK_EVENT,))
    assert calls == [head,head] and "Dos comprobaciones" in items(x)[0]["note"]
    assert len(x.rpc.starts) == 1 and not x.db.reserve_next()


@pytest.mark.parametrize("cap", [0, 1])
def test_inherited_budget_from_preview_to_stall(pilot,env,cap):
    from starlette.testclient import TestClient
    from orchestrator.web import create_app
    from test_workspace import HDR, InertDispatcher

    x = pilot
    auth = dict(json.loads(x.q["authority"]), max_followups=cap)
    # Construct the two existing forms of previously authorized draft.
    x.db.conn().execute("UPDATE goals SET authority=? WHERE id=?", (json.dumps(auth),x.g))
    x.q = x.rt.goals.get(x.g)
    app = create_app(x.cfg, x.db, InertDispatcher(), env.herdr, b"x"*32, remotes=x.m)
    loc = "/goals/" + x.g
    with TestClient(app,client=("127.0.0.1",4099)) as client:
        preview = client.get(loc, headers=HDR).text
        assert f"máximo {cap} por tarjeta" in preview
        x.policy = cycle.approved(x.rt,x.q,PLAN,x.form)
        approve(x)
        for n in range(1,cap+2):
            job = dispatch(x)
            (x.repo/"booking.sql").write_text((FILES / "booking-first.sql").read_text() + "\n"*n)
            finish(x,job,"")
            x.rt.tick()
            if n <= cap:
                assert items(x)[0]["state"] == "followup"
                x.rt.tick()
                x.rpc.start_value["turn"]["id"] = "limit-second"
        assert items(x)[0]["state"] == "stalled"
        page = client.get(loc,headers=HDR).text
        assert f"T1: agotado el límite de {cap}" in page and "0 correcciones disponibles" in page
        assert not x.db.reserve_next() and len(x.rpc.starts) == cap + 1


def test_ineligible_draft_and_stable_revision(pilot,env,monkeypatch):
    from starlette.testclient import TestClient
    from orchestrator.web import create_app
    from test_workspace import HDR, InertDispatcher
    x = pilot
    loc = "/goals/" + x.g
    app = create_app(x.cfg,x.db,InertDispatcher(),env.herdr,b"x"*32,remotes=x.m)
    with TestClient(app,client=("127.0.0.1",4099)) as client:
        assert 'name="cycle_enable"' in client.get(loc,headers=HDR).text
        auth = dict(json.loads(x.q["authority"]), one_attempt=True)
        x.db.conn().execute("UPDATE goals SET authority=? WHERE id=?", (json.dumps(auth),x.g))
        text = client.get(loc,headers=HDR).text
        assert 'name="cycle_enable"' not in text and "aprobación manual" in text
        x.db.conn().execute("UPDATE goals SET authority=? WHERE id=?", (x.q["authority"],x.g))
        approve(x)
        tag = client.get(loc+"/revision",headers=HDR).headers["etag"]
        headers = dict(HDR, **{"If-None-Match":tag})
        assert client.get(loc+"/revision",headers=headers).status_code == 304
        rt = x.db.wake_goals.__self__
        previous_cfg = rt.cfg
        monkeypatch.setattr(rt, "cfg", replace(previous_cfg, goal_cycle_tests={}))
        assert client.get(loc+"/revision",headers=headers).status_code == 204
        assert "prueba del proyecto está desactivada" in client.get(loc,headers=HDR).text
        monkeypatch.setattr(rt, "cfg", previous_cfg)
        status = rt.reviewer.limits.status
        original = status("aio")
        monkeypatch.setattr(rt.reviewer.limits, "status", lambda project: dict(
            original, policy=dict(original["policy"], max_calls_day=1)))
        assert client.get(loc+"/revision",headers=headers).status_code == 204
        assert "disponibles al consultar: 1" in client.get(loc,headers=HDR).text
        monkeypatch.setattr(rt.reviewer.limits, "status", status)
        from types import SimpleNamespace
        monkeypatch.setattr(cycle,"time",SimpleNamespace(time=lambda:x.policy["deadline"]+1))
        assert client.get(loc+"/revision",headers=headers).status_code == 204
        tag = client.get(loc+"/revision",headers=HDR).headers["etag"]
        assert client.get(loc+"/revision",headers=dict(HDR, **{"If-None-Match":tag})).status_code == 304
        assert "Plazo para nuevos envíos agotado" in client.get(loc,headers=HDR).text
