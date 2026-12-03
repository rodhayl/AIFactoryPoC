"""Two real queue reservations, two Git worktrees, one simulated ACP process."""
import json
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from orchestrator.goal_lanes import distinct, lane, resources
from orchestrator.goal_runtime import Runtime
from orchestrator.local_agent_bridge import LocalAgentConfig

from test_acp_executor import fake, wait
from test_orchestrator import env  # noqa: F401
from test_supervised_goals import qargs, repo, run


@pytest.mark.parametrize("first", ["goal", "ordinary"])
def test_first_use_overlaps_only_independent_certified_writer(env, monkeypatch, first):
    import orchestrator.goal_acp as mod
    e = env
    ordinary_cwd = repo(e.proj / "normal")
    goal_cwd = e.proj / "goal"
    run(ordinary_cwd, "worktree", "add", "-qb", "feature/goal", str(goal_cwd))
    launcher = fake(goal_cwd, "agy7", "success", "provider-new-ID")
    profile = LocalAgentConfig("fresh", "demo", "agy7", "", str(e.proj),
        agy_launcher=launcher, goal_new_checkout=str(goal_cwd), goal_new_branch="feature/goal",
        shared_resources=("isolated-fixture-A",))
    ordinary = NS(project_id="demo", machine_id="fixed", agent_id="partner",
        thread_id="separate-ID", project_path=str(ordinary_cwd), isolated_branch="base",
        shared_resources=(), acp="")
    cfg = replace(e.cfg, local_project_bridges=(profile,))
    # Replace only the machine-specific launcher home and external trust fixture.
    monkeypatch.setattr(mod, "validate_profile", lambda *_: goal_cwd)
    monkeypatch.setattr(mod, "trusted", lambda _: True)
    manager = NS(db=e.db, authority_id="fixture", local_runtime=lambda mid:
                 NS(config=ordinary) if mid == "fixed" else None)
    rt = Runtime(cfg, e.db, None, manager, call=lambda *_: {"tasks":[{
        "id":"T1","title":"Read","instructions":"Return the result.",
        "criteria":[{"kind":"receipt_text","label":"Text","text":"Done"}],"after":[]}]})
    d=e.db
    d.lane_for_job=lambda a,b: distinct(lane(manager,a), lane(manager,b))
    d.lane_resources=lambda j: resources(manager,j)
    d.remote_ready=lambda j: (True, "")
    def make_regular():
        return d.create_job(dedup_key="regular",project_id="demo",agent_id="partner",
            title="Regular unrelated work",instructions="Independent",criteria=["ok"],
            created_by="test",target={"mode":"remote_machine","machine_id":"fixed",
            "project_id":"demo","agent_id":"partner","thread_id":"separate-ID"})[0]
    def make_goal():
        args=qargs();args.update(machine="fresh",agent="agy7",session="",authority={
            "new_checkout":str(goal_cwd),"new_launcher":launcher,"work_branch":"feature/goal",
            "destination":"","owner":"","channel":"","allowed_paths":[],"human":False})
        gid=rt.goals.draft(**args);rt.tick();rt.goals.approve(gid,rt.goals.get(gid)["revision"]);rt.tick()
        job,=d.rows("SELECT j.* FROM jobs j JOIN goal_attempts a ON a.job=j.id WHERE a.goal=?",(gid,))
        return job["id"]
    a = make_goal() if first == "goal" else make_regular()
    b = make_regular() if first == "goal" else make_goal()
    goal, normal = (a,b) if first=="goal" else (b,a)
    assert d.reserve_next() == a
    # Same effect, alias, Git branch drift, or missing scope keeps the peer queued.
    ordinary.shared_resources=("isolated-fixture-A",)
    assert d.reserve_next() is None
    ordinary.shared_resources=()
    ordinary.acp=launcher
    assert d.reserve_next() is None
    ordinary.acp=""; ordinary.isolated_branch=""
    assert d.reserve_next() is None
    ordinary.isolated_branch="base"
    run(goal_cwd, "switch", "-qc", "moved")
    assert d.reserve_next() is None
    run(goal_cwd, "switch", "feature/goal")
    assert d.reserve_next() == b
    reservations = d.reservations()
    assert {r["job_id"] for r in reservations} == {normal,goal}
    assert not any(r["resource"].startswith("project:") for r in reservations)
    (ordinary_cwd/"in-progress").write_text("uncommitted colleague work")
    rt.new_acp.dispatch(goal)
    wait(rt.new_acp.executor(profile), goal);rt.tick()
    assert d.job(goal)["status"]=="succeeded" and d.job(normal)["status"]=="reserved"
    assert (ordinary_cwd/"in-progress").read_text()=="uncommitted colleague work"
    assert (goal_cwd/"prompts").read_text().splitlines()==["agy7"]
    assert not d.lane_for_job(d.job(goal), {**dict(d.job(normal)), "target_json":json.dumps({"mode":"legacy"})})


def test_pending_lane_never_claims_an_actual_session():
    a=("git","/one","work1",("new-goal","g1"),(),"provider","already-assigned",True)
    assert not distinct(a, ("git","/two","work2","already-assigned",()))
    assert not distinct(a, ("git","/two","work2","other",(),"provider","other",False))


def test_two_dispatches_overlap_and_close_independently(env, monkeypatch):
    """Full queue + both local transport implementations; providers are inert, not live agents."""
    import orchestrator.goal_acp as mod
    from orchestrator.local_agent_bridge import LocalAgentBridge
    from orchestrator.remote_machines import RemoteMachineManager
    from test_local_agent_bridge import Native, enqueue, receipt

    e=env
    regular=repo(e.proj/"regular"); work=e.proj/"separate"
    run(regular,"worktree","add","-qb","supervised",str(work))
    fixed=LocalAgentConfig("local-primary","aio","codex","native-thread",str(regular),
        "wOwn:p1","wOwn:p1","terminal-own","wOwn",True,True,True,isolated_branch="base")
    launcher=fake(work,"agy7","success","new-native")
    fresh=LocalAgentConfig("fresh","aio","agy7","",str(regular),agy_launcher=launcher,
                           goal_new_checkout=str(work),goal_new_branch="supervised")
    cfg=replace(e.cfg,local_agent_bridge=fixed,local_project_bridges=(fresh,))
    def never(*_args): pytest.fail("no network or external model for this fixture")
    m=RemoteMachineManager(cfg,transport=NS(call=never),secret_provider=never);m.bind_queue(e.db)
    native=Native(regular)
    m.local_bridge=LocalAgentBridge(m,native);m.local_bridge.register()
    machine=m.get_machine("local-primary")
    machine=m.verify(machine["id"],machine["revision"],"owner","verify-local-000001")
    m.action(machine["id"],"activate",machine["revision"],"activate-local-0001","owner")
    m.git_channel_guard=lambda _: (True,"")
    m.git_execution_test=lambda *_:"git_authorized_work"
    monkeypatch.setattr(mod,"validate_profile",lambda *_:work)
    monkeypatch.setattr(mod,"trusted",lambda _:True)
    rt=Runtime(cfg,e.db,None,m,call=lambda *_:{"tasks":[{
        "id":"T1","title":"Read","instructions":"Return the result.",
        "criteria":[{"kind":"receipt_text","label":"Text","text":"Done"}],"after":[]}]})
    # Ordinary dispatch is already in flight; its owner hasn't delivered a receipt.
    x=NS(m=m,db=e.db,cfg=cfg)
    nj=enqueue(x);assert e.db.reserve_next()==nj
    m.dispatch_queued(nj);assert len(native.prompts)==1 and e.db.job(nj)["attempts"]==1
    (regular/"uncommitted").write_text("colleague-is-still-working")
    g=rt.goals.draft(**qargs(p="aio",machine="fresh",agent="agy7",session="",authority={
        "new_checkout":str(work),"new_launcher":launcher,"work_branch":"supervised",
        "destination":"","owner":"","channel":"","allowed_paths":[],"human":False}))
    rt.tick();rt.goals.approve(g,rt.goals.get(g)["revision"]);rt.tick()
    gj=e.db.one("SELECT job FROM goal_attempts WHERE goal=?",(g,))["job"]
    assert e.db.reserve_next()==gj
    assert {r["job_id"] for r in e.db.reservations()}=={nj,gj}
    rt.new_acp.dispatch(gj);wait(rt.new_acp.executor(fresh),gj);rt.tick()
    assert (work/"prompts").read_text().splitlines()==["agy7"]
    assert rt.goals.get(g)["state"]=="complete" and e.db.job(gj)["status"]=="succeeded"
    assert e.db.job(nj)["status"] not in ("succeeded","failed","cancelled")
    assert {r["job_id"] for r in e.db.reservations()}=={nj}
    assert (regular/"uncommitted").read_text()=="colleague-is-still-working"
    remote=m.queued_remote_job("local-primary",nj);receipt(x,nj)
    m.refresh_job("local-primary",remote["id"],"owner")
    assert e.db.job(nj)["status"]=="succeeded" and not e.db.reservations()
    assert len(native.prompts)==1
