"""Relay current ACP permission prompts to the signed-in goal operator; never run a command."""
import hashlib
import json
import re
import unicodedata
from pathlib import Path
import secrets
import threading
import time
from .goals import need
from .reviews import contains_secret

SAFE_KINDS = {"read","edit","delete","move","search","execute","think","fetch","switch_mode","other"}


def identifier(s,limit):
    return isinstance(s,str) and 0<len(s)<=limit and all(unicodedata.category(x) not in ("Cc","Cf","Cs") for x in s)


def sensitive(x):
    if isinstance(x,dict):
        return any(re.search(r"password|passwd|api[_-]?key|access[_-]?token|auth[_-]?token|private[_-]?key|secret|credential|authorization",str(k),re.I) or sensitive(v) for k,v in x.items())
    return any(sensitive(v) for v in x) if isinstance(x,list) else False


def operation(params,cwd=None):
    if not isinstance(params,dict):return None
    call=params.get("toolCall")
    if not isinstance(call,dict): return None
    raw=call.get("rawInput")
    if not isinstance(raw,dict) or not raw: return None  # a friendly title is not a tool invocation
    kind=call.get("kind","other")
    if not isinstance(kind,str) or kind not in SAFE_KINDS:return None
    tool=call.get("toolCallId");title=call.get("title") or call.get("name") or kind
    if not identifier(tool,200) or not identifier(title,350) or sensitive(raw):return None
    for k,v in raw.items():
        if cwd and re.sub(r"[-_]","",k).lower() in {"cwd","workdir","workingdirectory"}:
            if not isinstance(v,str):return None
            try:
                base=Path(cwd).resolve()
                if not (base / v).resolve().is_relative_to(base):return None
            except (OSError,ValueError,RuntimeError):return None
    try:exact=json.dumps(raw,ensure_ascii=True,sort_keys=True,indent=2,allow_nan=False)
    except (TypeError,ValueError,RecursionError):return None
    if len(exact.encode())>12000 or contains_secret([raw,title,tool]): return None
    options=params.get("options")
    if not isinstance(options,list) or not all(isinstance(o,dict) for o in options):return None
    once=[o.get("optionId") for o in options if o.get("kind")=="allow_once"]
    if len(once)!=1 or not identifier(once[0],200):return None
    if sum(o.get("optionId")==once[0] for o in options)!=1:return None
    return {"tool":tool,"title":title,"kind":kind,"exact":exact},once[0]


class GoalPermissions:
    def __init__(self, db):
        self.db=db
        self.lock=threading.Lock()
        # Only a LIVE connection has a grantable prompt. Restart cannot resurrect permissions.
        self.requests={}

    def visible(self,g):
        with self.lock:
            return [dict(p["view"]) for p in self.requests.values()
                    if p["view"]["goal"]==g and not p["answer"]]

    def ask(self,g,jid,cfg,session,params,deadline,connected):
        if not isinstance(params,dict) or params.get("sessionId")!=session:return None
        if self.db.one("SELECT 1 FROM events WHERE job_id=? AND kind='acp_permission_denied'",(jid,)):
            return None
        parsed=operation(params,cfg.goal_new_checkout)
        if not parsed:
            self.db.event(jid,"acp_permission_opaque","El proveedor no detalló una operación autorizable una sola vez; no se concedió.")
            return None
        safe,option=parsed
        token=secrets.token_urlsafe(24)
        view=dict(safe,token=token,goal=g,job=jid,agent=cfg.agent_id,cwd=cfg.goal_new_checkout,session=session)
        fp=hashlib.sha256(json.dumps(view,sort_keys=True).encode()).hexdigest()
        event=threading.Event(); pending={"view":view,"answer":"","event":event}
        def current():
            if not connected() or time.monotonic()>=deadline:return False
            state=self.db.one("SELECT j.cancel_requested,q.paused,q.state FROM jobs j "
                              "JOIN goal_items i ON i.job=j.id JOIN goals q ON q.id=i.goal "
                              "WHERE j.id=? AND q.id=? AND i.state='running'",(jid,g))
            return bool(state and not state[0] and not state[1] and state[2]=="active")
        if not current():return None
        pending["current"]=current
        with self.lock:self.requests[token]=pending
        try:
            self.db.event(jid,"acp_permission_waiting","Petición nativa pendiente: "+fp)
            while current():
                if event.wait(min(0.5,max(0,deadline-time.monotonic()))):
                    if not current():return None
                    with self.lock:
                        return option if pending["answer"]=="allow" else None
            return None
        finally:
            with self.lock:self.requests.pop(token,None)

    def decide(self,g,token,jid,action,by):
        need(action in ("allow","deny"),"Decisión desconocida.")
        with self.lock:
            p=self.requests.get(token)
            need(p and not p["answer"] and p["view"]["goal"]==g and p["view"]["job"]==jid and p["current"](),
                 "Esta solicitud ya no está vigente. No se autorizó otra operación.")
            self.db.event(jid,"acp_permission_"+("allowed_once" if action=="allow" else "denied"),
                          by+" · "+hashlib.sha256(json.dumps(p["view"],sort_keys=True).encode()).hexdigest())
            p["answer"]=action;p["event"].set()
