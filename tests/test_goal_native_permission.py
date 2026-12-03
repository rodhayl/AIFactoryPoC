"""Actual subprocess + project-scoped web routes. No provider credentials or real tool use."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
import json
import time
import pytest
from starlette.testclient import TestClient
from test_acp_executor import fake, wait
from test_orchestrator import env  # noqa: F401
from test_goal_recovery_live import Inputs
from test_supervised_goals import qargs,repo
from test_workspace import HDR,InertDispatcher
from orchestrator.goal_permissions import operation
from orchestrator.local_agent_bridge import LocalAgentConfig
from orchestrator.web import create_app

ONCE=[{"kind":"allow_always","optionId":"persistent-NEVER"},{"kind":"allow_once","optionId":"provider-66"}]
def pkt(**kw):
    return {"options":ONCE,"toolCall":{"toolCallId":"i1","kind":"execute","title":"Revisar","rawInput":{"CommandLine":"git status"},**kw}}

def test_cannot_decide_from_title_persistent_option_secret_or_outside_root(tmp_path):
    assert operation(pkt())[1]=="provider-66"
    assert not operation(pkt(rawInput={}))
    assert not operation({**pkt(),"options":ONCE[:1]})
    assert not operation({**pkt(),"options":ONCE+[ONCE[1]]})
    assert not operation(pkt(rawInput={"Authorization":"sensitive"}))
    assert not operation(pkt(rawInput={"cwd":"..","command":"ls"}),tmp_path)
    assert not operation(pkt(title="run\u202efile"))
    assert not operation(pkt(rawInput={"v":float("nan")}))

ASK=r"""
        if case in ('relay','two','deny'):
            for n,command in enumerate(['git status && git branch -a'] if case=='relay' else ['git status && git branch -a','write different file']):
                callid='tc-'+str(n)
                emit(method='session/update',params={'sessionId':session,'update':{
                    'sessionUpdate':'tool_call','toolCallId':callid,'title':'Inspeccionar','kind':'execute',
                    'rawInput':{'CommandLine':command,'Cwd':str(root)}}})
                emit(id=80+n,method='session/request_permission',params={'sessionId':session,
                    'toolCall':{'toolCallId':callid},'options':[
                    {'kind':'allow_always','optionId':'permanent-NO'},{'kind':'allow_once','optionId':'once-'+str(n)}]})
                received=json.loads(sys.stdin.readline())['result']['outcome']
                with (root/'decisions').open('a') as f:f.write(json.dumps(received)+'\n')
"""
def until(fn):
    for _ in range(300):
        value=fn()
        if value:return value
        time.sleep(.01)
    raise AssertionError("No apareció solicitud vigente")

@pytest.mark.parametrize("mode",["relay","two","deny","old-cancel"])
def test_live_selection_via_web_no_wildcard_no_replay(env,monkeypatch,mode):
    from orchestrator import goal_acp
    w=repo(env.proj/"work");exe=fake(w,"agy7","permission" if mode=="old-cancel" else mode,"provider-sid");p=Path(exe)
    s=p.read_text().replace("        if case=='permission':",ASK+"\n        if case=='permission':")
    p.write_text(s)
    cfg=replace(env.cfg,local_project_bridges=(LocalAgentConfig("machine","demo","agy7","",str(env.proj),
        agy_launcher=exe,goal_new_checkout=str(w),goal_new_branch="base"),))
    app=create_app(cfg,env.db,InertDispatcher(),env.herdr,b"x"*32)
    rt=env.db.wake_goals.__self__;rt.remotes=NS(authority_id="fixture")
    monkeypatch.setattr(goal_acp,"validate_profile",lambda *_:w)
    monkeypatch.setattr(goal_acp,"trusted",lambda _:True)
    rt.call=lambda *_:{"tasks":[{"id":"T1","title":"Return Done","instructions":"Return Done",
         "criteria":[{"kind":"receipt_text","label":"Expected","text":"Done"}],"after":[]}]}
    g=rt.goals.draft(**qargs(machine="machine",agent="agy7",session="",by=HDR['tailscale-user-login'],
        authority={"new_checkout":str(w),"new_launcher":exe,"work_branch":"base","destination":"","owner":"",
        "channel":"","allowed_paths":[],"human":False}));url="/goals/"+g
    with TestClient(app,client=("127.0.0.1",4099)) as c:
        rt.tick();rev=rt.goals.get(g)["revision"];rt.goals.approve(g,rev);rt.tick()
        jid=env.db.reserve_next()
        if mode=="old-cancel":
            # 059 (before this broker): the client cancelled; user neither approved nor denied.
            original=rt.new_acp.permissions
            rt.new_acp.permissions=NS(visible=original.visible,ask=lambda *_:None)
            rt.new_acp.dispatch(jid);wait(rt.new_acp.executor(cfg.local_project_bridges[0]),jid)
            rt.new_acp.permissions=original;rt.tick()
            rt.tick();old=jid;assert len(env.db.jobs())==1
            page=c.get(url,headers=HDR).text
            assert "Reanudar y revisar el próximo permiso" in page and "Permitir sólo esta vez" not in page
            f={"csrf":Inputs(page).csrf,"revision":rt.goals.get(g)["revision"],"item":"T1","from_job":old,"request_decision":"1"}
            assert c.post(url+"/resume-item",data=f,headers=HDR,follow_redirects=False).status_code==303
            (w/"scenario").write_text("relay");rt.tick();jid=env.db.reserve_next();assert jid and jid!=old
        rt.new_acp.dispatch(jid)
        pending=lambda:rt.new_acp.permissions.visible(g)
        try:
            a=until(pending)[0];html=c.get(url,headers=HDR).text
            assert "Permitir sólo esta vez" in html and "git status &amp;&amp; git branch -a" in html and "permanent-NO" not in html
            form={"csrf":Inputs(html).csrf,"revision":rt.goals.get(g)["revision"],"from_job":jid,"token":a["token"],"decision":"deny" if mode=="deny" else "allow"}
            def post(f):return c.post(url+"/permission",headers=HDR,data=f,follow_redirects=False)
            assert post({**form,"csrf":"invalid"}).status_code!=303
            assert post({**form,"from_job":"other"}).status_code!=303
            assert not (w/"decisions").exists()
            assert post(form).status_code==303
            if mode=="two":
                b=until(lambda: next((p for p in pending() if p["token"]!=a["token"]),None))
                assert 'write different file' in b['exact']
                assert post(form).status_code!=303
                assert post({**form,"token":b["token"],"decision":"deny"}).status_code==303
            wait(rt.new_acp.executor(cfg.local_project_bridges[0]),jid);rt.tick()
            out=[json.loads(x) for x in (w/"decisions").read_text().splitlines()]
            yes={"outcome":"selected","optionId":"once-0"};no={"outcome":"cancelled"}
            assert out==({"relay":[yes],"old-cancel":[yes],"two":[yes,no],"deny":[no,no]}[mode])
            assert len((w/"prompts").read_text().splitlines())==(2 if mode=="old-cancel" else 1) and len((w/"creations").read_text().splitlines())==1
            assert rt.goals.get(g)["state"]==("complete" if mode in ("relay","old-cancel") else "active")
            assert not pending() and post(form).status_code!=303
            assert "Reanudar y revisar el próximo permiso" not in c.get(url,headers=HDR).text
        finally:
            for a in pending():
                rt.new_acp.permissions.decide(g,a["token"],jid,"deny","test-fixture-teardown")
