import json, re, subprocess
from pathlib import Path
from types import SimpleNamespace as NS
from dataclasses import replace
import pytest
from starlette.testclient import TestClient
from orchestrator.db import DB
from orchestrator.goals import Goals, GoalError, enc, digest
from orchestrator.goal_git import Mailbox, identity, sha, scoped_head, git_proof
from orchestrator.goal_lanes import distinct, certified, resources, lane
from orchestrator.goal_runtime import Runtime
from orchestrator.goal_web import routes
from orchestrator.web import create_app
from test_orchestrator import env
from test_workspace import HDR, InertDispatcher
from orchestrator.reviews import Reviewer, ReviewStore


def run(p, *cmd):
    return subprocess.check_output(["git", "-C", str(p), *cmd], text=True).strip()


def repo(p):
    p.mkdir()
    run(p, "init", "-q", "-b", "base")
    run(p, "config", "user.email", "fixture@localhost")
    run(p, "config", "user.name", "Fixture")
    (p / "initial").write_text("original")
    run(p, "add", "initial")
    run(p, "commit", "-qm", "base")
    return p


def write(p, name, value):
    (p / name).write_text(value)
    run(p, "add", name)
    run(p, "commit", "-qm", name)
    return sha(p, "HEAD")


plan = [
    {
        "id": "T1",
        "title": "Estado",
        "instructions": "Añade el estado visible.",
        "criteria": [
            {
                "label": "El archivo muestra listo",
                "kind": "git_text",
                "path": "estado.txt",
                "text": "listo",
            }
        ],
        "after": [],
    }
]


def qargs(**kw):
    a = dict(
        key="a" * 20,
        p="demo",
        objective="Entregar estado",
        scope="Sólo la demo",
        pid="gemma",
        pr=1,
        machine="m1",
        agent="agy7",
        session="s7",
        by="owner",
        authority={
            "destination": "integration",
            "owner": "dot",
            "channel": "git",
            "work_branch": "t1",
            "human": False,
        },
    )
    return dict(a, **kw)


class Manager:
    def __init__(self, db, p=None):
        self.db = db
        self.p = p
        self.receipt = {}
        self.j = None

    def bind_queue(self, *args):
        return self

    def list_machines(self):
        return [
            dict(
                id="m1",
                projects=["demo"],
                agents={"demo": ["agy7"]},
                status="ready",
                capabilities={
                    "demo": {
                        "projects": [
                            {
                                "project_id": "demo",
                                "agents": [
                                    {
                                        "agent_id": "agy7",
                                        "thread_id": "s7",
                                        "dispatch_enabled": True,
                                        "operations": ["dispatch"],
                                    }
                                ],
                            }
                        ]
                    }
                },
            )
        ]

    def local_runtime(self, m):
        return (
            NS(
                config=NS(
                    project_id="demo",
                    agent_id="agy7",
                    thread_id="s7",
                    project_path=str(self.p),
                )
            )
            if self.p
            else None
        )

    def _submission(self, m, payload, active):
        return dict(
            mode="remote_machine",
            machine_id=m,
            **{k: payload[k] for k in ("agent_id", "project_id", "thread_id")},
            remote_dependencies=[],
        )

    def _closures(self):
        return self

    def queued_remote_job(self, m, jid):
        c = self.receipt
        return dict(
            id="dispatch",
            identity=c["identity"],
            result={"receipt_id": c["receipt_id"]},
        )

    def get(self, rid):
        return dict(
            integrity=True, receipt=self.receipt, receipt_sha256=digest(self.receipt)
        )

    def finish(self, jid, head, txt=""):
        j = self.db.job(jid)
        self.receipt = {
            "identity": dict(
                project_id="demo",
                agent_id="agy7",
                thread_id="s7",
                machine_id="m1",
                dispatch_id="dispatch",
                task_id=j["task_id"],
            ),
            "technical_status": "succeeded",
            "receipt_id": "r-" + jid,
            "summary": "Commit " + head,
            "evidence": [
                {
                    "id": "tests1",
                    "kind": "tests",
                    "content": txt or "Pruebas ejecutadas con código cero.",
                }
            ],
        }
        self.db.update_job(jid, status="succeeded")


def test_roundtrip_one_followup_no_repeat_git_and_dot(tmp_path):
    p = repo(tmp_path / "r")
    run(p, "branch", "integration")
    run(p, "switch", "-qc", "t1")
    d = DB(tmp_path / "db")
    m = Manager(d, p)
    rt = Runtime(NS(goal_channels={}), d, None, m, call=lambda *a: {"tasks": plan})
    g = rt.goals.draft(**qargs())
    rt.tick()
    q = rt.goals.get(g)
    assert q["state"] == "draft" and not d.jobs()
    assert rt.goals.draft(**qargs()) == g
    with pytest.raises(GoalError):
        rt.goals.approve(g, 999)
    rt.goals.approve(g, q["revision"])
    rt.goals.approve(g, q["revision"])
    rt.tick()
    first = rt.goals.items(g)[0]["job"]
    m.finish(first, write(p, "estado.txt", "a medias"))
    rt.tick()
    assert rt.goals.items(g)[0]["state"] == "followup"
    rt.tick()
    second = rt.goals.items(g)[0]["job"]
    rt.goals.pause(g, True)
    head = write(p, "estado.txt", "listo")
    m.finish(second, head)
    rt.tick()
    assert rt.goals.items(g)[0]["state"] == "running"
    rt.goals.pause(g, False)
    rt.tick()
    rt.tick()
    assert len(d.jobs()) == 2 and len({j["task_id"] for j in d.jobs()}) == 1
    e = dict(d.one("SELECT * FROM goal_deliveries"))
    assert rt.goals.get(g)["state"] == "active" and e["state"] == "pending"
    # Real isolated local bare repository, not a remote service or evidence that dot actually received anything.
    remote = tmp_path / "remote"
    run(p, "init", "--bare", str(remote))
    run(p, "remote", "add", "origin", str(remote))
    run(p, "push", "origin", "t1:refs/heads/coordination/goal", "integration")
    cfg = dict(
        checkout=str(p),
        project="demo",
        branch="coordination/goal",
        origin=str(remote),
        recipient="dot",
    )
    rt.cfg.goal_channels = {"demo": cfg}
    rt.deliver(rt.goals.get(g), e)
    at = Mailbox(cfg).refresh()
    assert Mailbox(cfg).read(at, "goal-events/index.json")["events"] == [e["id"]]
    assert d.one("SELECT state FROM goal_deliveries")[0] == "published"
    # Early receipt handling never switches a task checkout, nor grants an agent human acceptance.
    ack = {
        "schema": "aio-goal-receipt/1",
        "state": "received",
        "event": e["id"],
        "recipient": "dot",
    }
    with pytest.raises(GoalError):
        rt.record(rt.goals.get(g), e, dict(ack, recipient="someone"), integrated=False)
    rt.record(rt.goals.get(g), e, ack, integrated=False)
    rt.record(rt.goals.get(g), e, ack, integrated=False)
    done = {
        **ack,
        "state": "integrated",
        "destination": "integration",
        "merged": head,
        "checks": ["Comprobación combinada sobre el SHA integrado"],
    }
    with pytest.raises(GoalError):
        rt.record(rt.goals.get(g), e, done, integrated=True)
    run(p, "push", "origin", head + ":refs/heads/integration")
    rt.record(rt.goals.get(g), e, done, integrated=True)
    rt.goals.close(g)
    assert rt.goals.get(g)["state"] == "complete" and identity(p)[1] == "t1"


def test_approval_cannot_add_path_or_cycle(tmp_path):
    g = Goals(DB(tmp_path / "db"))
    gid = g.draft(**qargs())
    for a in [
        dict(plan[0], after=["T1"]),
        dict(plan[0], criteria=[dict(plan[0]["criteria"][0], path="../escape")]),
        dict(plan[0], shell="anything"),
    ]:
        with pytest.raises(GoalError):
            g.save(gid, 1, [a])
    with pytest.raises(GoalError):
        g.configure("demo", "dot", "main", "git", 0)
    assert not g.db.jobs()


def test_changed_wrong_base_symlink_not_evidence(tmp_path):
    p = repo(tmp_path / "w")
    base = sha(p, "HEAD")
    run(p, "switch", "-qc", "feature")
    (p / "linked").symlink_to("initial")
    run(p, "add", "linked")
    run(p, "commit", "-qm", "link")
    head = sha(p, "HEAD")
    assert scoped_head(p, base, {"summary": head}) == head
    assert not git_proof(
        p, base, head, {"kind": "git_text", "path": "linked", "text": "original"}
    )
    assert not scoped_head(p, base, {"summary": base})
    run(p, "switch", "-q", "base")
    assert not scoped_head(p, base, {"summary": head})


def test_lane_locks_two_writers_and_blocks_shared_effect(tmp_path):
    p = repo(tmp_path / "w")
    p2 = tmp_path / "w2"
    run(p, "worktree", "add", "-qb", "work2", str(p2))
    d = DB(tmp_path / "db")

    def member(path, br, id, shared=()):
        return NS(
            config=NS(
                project_id="demo",
                machine_id="m" + id,
                agent_id="a" + id,
                thread_id="s" + id,
                project_path=str(path),
                isolated_branch=br,
                shared_resources=shared,
            )
        )

    m1, m2 = member(p, "base", "1"), member(p2, "work2", "2")
    m = NS(db=d, local_runtime=lambda mid: {"m1": m1, "m2": m2}.get(mid))
    d.lane_for_job = lambda a, b: distinct(lane(m, a), lane(m, b))
    d.lane_resources = lambda j: resources(m, j)
    d.remote_ready = lambda j: (True, "")

    def post(i):
        return d.create_job(
            dedup_key=str(i),
            project_id="demo",
            agent_id="a" + str(i),
            title="Concurrent work",
            instructions="do",
            criteria=["ok"],
            created_by="test",
            target={
                "mode": "remote_machine",
                "project_id": "demo",
                "machine_id": "m" + str(i),
                "agent_id": "a" + str(i),
                "thread_id": "s" + str(i),
            },
        )[0]

    a, b, c = post(1), post(2), post(3)
    assert d.reserve_next() == a
    m1.config.shared_resources = m2.config.shared_resources = ("deployment",)
    assert d.reserve_next() is None
    m2.config.shared_resources = ()
    assert d.reserve_next() == b and d.reserve_next() is None
    assert {x["job_id"] for x in d.reservations()} == {a, b}
    (p2 / "dirty").write_text("do not touch")
    third = tmp_path / "internal"
    run(p, "worktree", "add", "-qb", "integrator", str(third))
    head = write(p, "part1", "1")
    run(third, "merge", "--ff-only", head)
    assert (p2 / "dirty").read_text() == "do not touch" and identity(p2)[1] == "work2"


@pytest.mark.parametrize("without_integration", [False, True])
def test_browser_forms_create_edit_approve_and_existing_kanban(env, without_integration):
    e = env
    p = repo(e.proj / "inside")
    run(p, "switch", "-qc", "t1")
    m = Manager(e.db, p)
    rev = Reviewer(e.db, ReviewStore(e.cfg.data_dir / "r.db"), allow_calls=True)
    rev.store.save_profile(
        {
            "id": "gemma",
            "label": "Gemma",
            "mode": "completion",
            "provider": "local_openai",
            "model": "test",
            "api_base": "http://127.0.0.1:18081/v1",
        },
        0,
    )
    app = create_app(e.cfg, e.db, InertDispatcher(), e.herdr, b"x" * 32, reviewer=rev)
    rt = e.db.wake_goals.__self__
    rt.remotes = m
    rt.call = lambda *args: {"tasks": plan}
    with TestClient(app, client=("127.0.0.1", 4099)) as c:
        new = c.get("/goals/new", headers=HDR)
        assert new.status_code == 200 and "agy7" in new.text and "Gemma" in new.text
        from html.parser import HTMLParser

        class Inputs(HTMLParser):
            def handle_starttag(self, tag, attrs):
                v = dict(attrs)
                if tag == "input" and v.get("name") in ("csrf", "key"):
                    self.items[v["name"]] = v["value"]

        ins = Inputs()
        ins.items = {}
        ins.feed(new.text)
        key = next(iter({digest(b) for b in rt.bindings()}))
        data = {
            **ins.items,
            "binding": key,
            "profile": "gemma",
            "objective": "Mostrar resultado",
            "scope": "Demo, sin integración",
        }
        assert (
            c.post("/goals", data=dict(data, csrf="bad"), headers=HDR).status_code
            == 403
        )
        ans = c.post("/goals", data=data, headers=HDR, follow_redirects=False)
        assert ans.status_code == 303
        assert (
            c.post("/goals", data=data, headers=HDR, follow_redirects=False).headers[
                "location"
            ]
            == ans.headers["location"]
        )
        loc = ans.headers["location"]
        if without_integration:
            rt.call = lambda *_: {"tasks": [{"id":"T1", "title":"Texto", "instructions":"Devuelve listo.",
                                               "criteria":[{"kind":"receipt_text", "label":"Texto", "text":"listo"}],
                                               "after":[]}]}
            q = rt.goals.get(loc.rsplit("/", 1)[1])
            auth = json.loads(q["authority"])
            auth.update(owner="dot", channel="git", destination="integration")
            e.db.conn().execute("UPDATE goals SET authority=? WHERE id=?", (json.dumps(auth), q["id"]))
        rt.tick()
        html = c.get(loc, headers=HDR)
        assert "Aprobar y empezar" in html.text and not e.db.jobs()
        f = {
            "csrf": ins.items["csrf"],
            "revision": 2,
            "title_0": "Título editado",
            "order_0": 1,
        }
        if without_integration:
            f.update(without_integration="1", one_attempt="1")
        assert (
            c.post(
                loc + "/approve", data=f, headers=HDR, follow_redirects=False
            ).status_code
            == 303
        )
        rt.tick()
        assert len(e.db.jobs()) == 1 and e.db.jobs()[0]["title"] == "Título editado"
        tid = e.db.jobs()[0]["task_id"]
        task = c.get("/tasks/" + tid, headers=HDR)
        assert task.status_code == 200
        assert f'href="{loc}#goal-item-T1"' in task.text
        assert 'id="goal-item-T1"' in c.get(loc, headers=HDR).text
        assert len(e.db.jobs()) == 1
        if without_integration:
            auth = json.loads(rt.goals.get(q["id"])["authority"])
            assert (auth["destination"], auth["owner"], auth["channel"]) == ("", "", "")
            assert auth["one_attempt"]
            gid = q["id"]
            card = json.loads(rt.goals.get(gid)["plan"])[0]
            rt.goals.outcome(gid, card, e.db.jobs()[0]["id"], {}, ["Falta evidencia"], "")
            rt.tick()
            assert rt.goals.items(gid)[0]["state"] == "stalled" and len(e.db.jobs()) == 1
        from test_workspace import job
        ordinary = job(e, "ordinary", status="succeeded")
        task = c.get("/tasks/" + ordinary["task_id"], headers=HDR)
        assert task.status_code == 200 and "#goal-item-" not in task.text


def test_merge_conflict_and_moved_base_never_changes_other_worktree(tmp_path):
    from scripts.prepare_goal_integration import prepare

    r = repo(tmp_path / "repo")
    t1 = tmp_path / "t1"
    t2 = tmp_path / "t2"
    run(r, "branch", "integration")
    run(r, "worktree", "add", "-qb", "alpha", str(t1))
    run(r, "worktree", "add", "-qb", "beta", str(t2))
    a = write(t1, "initial", "izquierda")
    b = write(t2, "initial", "derecha")
    (t2 / "personal").write_text("preservar")
    base = sha(r, "refs/heads/integration")
    with pytest.raises(ValueError, match="base cambió"):
        prepare(r, tmp_path / "no", "integration", a, [a, b])
    result = prepare(r, tmp_path / "out", "integration", base, [a, b])
    assert result["state"] == "resolve_in_integrator_workspace" and result[
        "conflicts"
    ] == ["initial"]
    assert (
        sha(r, "refs/heads/integration") == base
        and (t2 / "personal").read_text() == "preservar"
    )
    assert run(t2, "branch", "--show-current") == "beta"
    out = tmp_path / "out"
    (out / "initial").write_text("izquierda y derecha")
    run(out, "add", "initial")
    run(out, "commit", "-qm", "Integrar ambas entregas")
    assert (
        run(out, "merge-base", "--is-ancestor", a, "HEAD")
        == run(out, "merge-base", "--is-ancestor", b, "HEAD")
        == ""
    )


def test_separate_text_artifact_from_claim_and_never_issue_on_permission(tmp_path):
    db = DB(tmp_path / "store.db")
    m = Manager(db)
    rt = Runtime(NS(goal_channels={}), db, None, m, call=lambda *_: None)
    g = rt.goals.draft(
        **qargs(
            authority={
                "destination": "",
                "owner": "",
                "channel": "",
                "work_branch": "",
                "human": True,
            }
        )
    )
    a = dict(
        plan[0],
        criteria=[
            {
                "label": "El texto pedido incluye una frase",
                "kind": "receipt_text",
                "text": "Proyecto entregado",
            }
        ],
    )
    rev = rt.goals.save(g, 1, [a])
    rt.goals.approve(g, rev)
    rt.tick()
    job = rt.goals.items(g)[0]["job"]
    m.finish(job, "")
    m.receipt["evidence"] = [
        {
            "id": "out",
            "kind": "result",
            "content": enc(
                {
                    "source": "acp_agent_report",
                    "report": {"summary": "Proyecto entregado con su descripción."},
                }
            ),
        }
    ]
    rt.tick()
    assert (
        rt.goals.get(g)["state"] == "await_accept"
        and db.one("SELECT state FROM goal_deliveries")[0] == "not_required"
    )
    assert "texto entregado" in rt.goals.items(g)[0]["result"]


def test_unattributed_git_ack_is_not_a_receipt(tmp_path, monkeypatch):
    import orchestrator.goal_git as goal_git
    path = 'goal-events/ack/' + 'a' * 64 + '.json'
    head = '2' * 40
    authored = '1' * 40
    fingerprint = 'D' * 40
    value = {'recipient': 'dot', 'state': 'received'}
    mailbox = Mailbox(dict(checkout=str(tmp_path), branch='coordination/goal'))
    monkeypatch.setattr(mailbox, 'read', lambda *_: value)
    monkeypatch.setattr(goal_git, 'file_bytes', lambda *_: b'same bytes')
    def fake_git(repo, *args):
        return authored if args[0] == 'log' else signature
    monkeypatch.setattr(goal_git, 'git', fake_git)
    with pytest.raises(GoalError, match='firmante'):
        mailbox.read_receipt(head, path)
    mailbox.v['signer'] = fingerprint
    signature = 'N'
    with pytest.raises(GoalError, match='firma'):
        mailbox.read_receipt(head, path)
    signature = 'G ' + 'E' * 40
    with pytest.raises(GoalError, match='firma'):
        mailbox.read_receipt(head, path)
    signature = 'G ' + fingerprint
    assert mailbox.read_receipt(head, path) == value


def test_explicit_demo_worktree_can_coexist_with_legacy_checkout(tmp_path):
    from orchestrator.goal_lanes import certified, distinct
    from orchestrator.local_agent_bridge import LocalAgentConfig, validate_distinct_owners
    p = repo(tmp_path / "isolated-origin")
    other = tmp_path / "unrelated-legacy"
    other.mkdir()
    legacy = LocalAgentConfig("demo-existing", "demo", "agy", "session-old", str(other),
                              agy_launcher="/usr/local/bin/agy")
    new = LocalAgentConfig("demo-isolated", "demo", "agy7", "session-new", str(p),
                           agy_launcher="/usr/local/bin/agy7", isolated_branch="base")
    validate_distinct_owners([legacy, new])
    assert certified(new) and not distinct(certified(legacy), certified(new))
    with pytest.raises(ValueError):
        validate_distinct_owners([legacy, LocalAgentConfig(
            "demo-unverified", "demo", "agy7", "session-unverified", str(p),
            agy_launcher="/usr/local/bin/agy7")])
