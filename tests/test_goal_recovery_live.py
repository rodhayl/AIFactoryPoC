from dataclasses import replace
from html.parser import HTMLParser
from types import SimpleNamespace as NS
import json
import pytest
from starlette.testclient import TestClient

from orchestrator.local_agent_bridge import LocalAgentConfig
from orchestrator.web import create_app
from test_acp_executor import fake,wait
from test_orchestrator import env  # noqa: F401
from test_supervised_goals import qargs,repo
from test_workspace import HDR,InertDispatcher


class Inputs(HTMLParser):
    def __init__(self,html):
        super().__init__(); self.csrf=""; self.watch=""
        self.feed(html)
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if a.get("name")=="csrf": self.csrf=a.get("value")
        if "data-goal-watch" in a: self.watch=a["data-goal-watch"]


@pytest.mark.parametrize("case,manual", [("invalid",False),("invalid-answer",False),("invalid",True),("legacy-stall",False),("permission",False),("new_prompt_lost",False)])
def test_same_goal_recovery_and_conditional_visible_state(env,monkeypatch,case,manual):
    from orchestrator import goal_acp
    w=repo(env.proj/"work");exe=fake(w,"agy7",("invalid" if case in ("legacy-stall","invalid-answer") else case),"provider-sid")
    cfg=replace(env.cfg,local_project_bridges=(LocalAgentConfig("machine","demo","agy7","",str(env.proj),
        agy_launcher=exe,goal_new_checkout=str(w),goal_new_branch="base"),))
    app=create_app(cfg,env.db,InertDispatcher(),env.herdr,b"x"*32)
    rt=env.db.wake_goals.__self__;rt.remotes=NS(authority_id="fixture")
    monkeypatch.setattr(goal_acp,"validate_profile",lambda *_:w)
    monkeypatch.setattr(goal_acp,"trusted",lambda _:True)
    calls=[]
    def model(_,q,kind,payload,rid):
        calls.append((kind,rid))
        if kind=="recovery": return {"next":"report"}
        return {"tasks":[{"id":"T1","title":"Return Done","instructions":"Return Done",
                      "criteria":([{"kind":"answer","label":"Explica la decisión"}] if case=="invalid-answer" else [{"kind":"receipt_text","label":"Expected","text":"Done"}]),"after":[]}]}
    rt.call=model
    args=qargs(machine="machine",agent="agy7",session="",authority={"new_checkout":str(w),
        "new_launcher":exe,"work_branch":"base","destination":"","owner":"","channel":"",
        "allowed_paths":[],"human":False,"one_attempt":manual})
    g=rt.goals.draft(**args);url="/goals/"+g
    with TestClient(app,client=("127.0.0.1",4099)) as c:
        initial=c.get(url,headers=HDR);p=Inputs(initial.text);assert p.watch
        assert "goal-watch.js" in initial.text
        from orchestrator.web import SECURITY_HEADERS
        base = SECURITY_HEADERS["Content-Security-Policy"]
        page = cfg.public_origin + url
        assert initial.headers["Content-Security-Policy"] == base + f"; connect-src {page} {page}/revision"
        for other in ("/goals", url+"/revision", "/goals/g00000000000000"):
            assert c.get(other,headers=HDR).headers["Content-Security-Policy"] == base
        assert c.get(url,headers={**HDR,"tailscale-user-login":"untrusted"}).headers["Content-Security-Policy"] == base
        conditional={**HDR,"if-none-match":'"'+p.watch+'"'}
        assert c.get(url+"/revision",headers=conditional).status_code==304 and not env.db.jobs()
        rt.tick();r=rt.goals.get(g)["revision"];rt.goals.approve(g,r)
        assert c.get(url+"/revision",headers=conditional).status_code==204
        def turn():
            jid=env.db.reserve_next();assert jid;rt.new_acp.dispatch(jid)
            wait(rt.new_acp.executor(cfg.local_project_bridges[0]),jid);rt.tick();return jid
        rt.tick();original=turn();it=rt.goals.items(g)[0]
        if case=="invalid-answer":
            assert it["state"]=="followup" and [k for k,_ in calls]==["plan"]
            assert "informe final no era válido" in it["cause"] and len(env.db.jobs())==1
            return
        if case in ("permission","new_prompt_lost"):
            for _ in range(3): rt.tick()
            assert len(env.db.jobs())==1 and len((w/"prompts").read_text().splitlines())==1
            h=c.get(url,headers=HDR).text
            assert "Reanudar esta tarea" not in h
            if case=="permission":
                assert it["state"]=="stalled" and "permiso" in h.lower()
            else: assert env.db.job(original)["status"]=="uncertain"
            return
        if case=="legacy-stall":
            # A snapshot of the old app had no actionable diagnostic, but retained a genuine terminal receipt.
            env.db.conn().execute("UPDATE goal_items SET state='stalled',cause=?,note='Sin avance nuevo' "
                                  "WHERE goal=? AND job=?",(json.dumps(["Resolver el fallo técnico acreditado en el recibo."]),g,original))
            rt.tick();it=rt.goals.items(g)[0]
        if manual:
            assert it["state"]=="stalled";rt.tick()
            html=c.get(url,headers=HDR);assert "Reanudar esta tarea" in html.text
            data={"csrf":Inputs(html.text).csrf,"revision":r,"item":"T1","from_job":original}
            assert c.post(url+"/resume-item",data=data,headers=HDR,follow_redirects=False).status_code==303
            assert c.post(url+"/resume-item",data=data,headers=HDR,follow_redirects=False).status_code==303
        else:
            assert it["state"]=="followup"
        (w/"scenario").write_text("success");rt.tick();second=turn();rt.tick()
        assert rt.goals.get(g)["state"]=="complete"
        assert {j["id"] for j in env.db.jobs()}=={original,second}
        assert len({j["task_id"] for j in env.db.jobs()})==1
        assert len((w/"creations").read_text().splitlines())==1
        assert len((w/"prompts").read_text().splitlines())==2
        assert "no era válido" in (w/"prompt-text").read_text()
        assert [k for k,_ in calls]==["plan","recovery"]
        final=c.get(url,headers=HDR).text
        assert "Criterios comprobados" in final and 'data-goal-active="0"' in final
        assert c.get(url,headers=HDR).headers["Content-Security-Policy"] == base
