"""Git facts from scoped, retained receipts: a reported hash is a pointer, never proof alone."""
import hashlib
import json
import re
from .goal_git import scoped_head, git, identity, git_proof, sha

# Exact historical atomic labels, not fuzzy classification of compound claims.
LEGACY = {"sha del commit","sha de commit","hash del commit","commit sha","commit hash"}

def sha_criterion(c):
    label=" ".join(str(c.get("label","")).casefold().strip(" .:").split())
    return c.get("kind")=="git_commit" or (c.get("kind")=="receipt" and label in LEGACY)

def requires_attachment(criterion):
    return criterion["kind"] == "receipt" and not sha_criterion(criterion)


def commit_reference(repo,base,receipt):
    if not repo or not base:return None
    fields=[]; matches={}
    for ev in receipt.get("evidence",[]):
        try:
            raw=ev["content"]
            if ev.get("kind")!="result" or hashlib.sha256(raw.encode()).hexdigest()!=ev["sha256"]:continue
            v=json.loads(raw); r=v["report"]
            if v.get("source") not in ("acp_agent_report","native_agent_report") or r.get("declared_outcome")!="completed":continue
            # Never extract commit candidates from prompt, report hash, job IDs, or transport metadata.
            strings=[r.get("summary","")]+[x.get("evidence","") for x in r.get("criteria",[]) if isinstance(x,dict) and x.get("met") is True]
            for text in strings:
                if isinstance(text,str):
                    for s in re.findall(r"(?<![0-9a-fA-F])[0-9a-f]{40}(?![0-9a-fA-F])",text):
                        fields.append(s);matches[s]=ev["id"]
        except (TypeError,ValueError,KeyError,AttributeError):continue
    head=scoped_head(repo,base,fields) if fields else ""
    if not head:return None
    return {"kind":"git_commit","head":head,"base":base,"source":matches[head]}

def scoped_paths(repo,base,head,allowed):
    if not allowed:return True
    raw=git(repo,"diff","--no-renames","--name-only","-z",base,head,"--",binary=True)
    names=[n.decode() for n in raw.split(b"\x00") if n]
    return all(any(n==p or n.startswith(p+"/") for p in allowed) for n in names)

SCOPE_NOTE = "El commit contiene cambios fuera de las rutas aprobadas; no se ofrece al integrador."


def previous_text_commit(rt, q, item, task):
    """A repeated historical reference is not a new Git delivery on a text-only continuation."""
    from .goal_recovery import diagnosis

    auth = json.loads(q["authority"])
    if (not auth.get("delivery_only") or auth.get("destination") or auth.get("owner") or auth.get("channel")
            or not auth.get("new_checkout") or not auth.get("work_branch") or item["attempt"] < 2
            or not task["criteria"] or any(c["kind"] != "answer" for c in task["criteria"])):
        return ""
    attempts = rt.db.rows(
        "SELECT a.job,a.base,j.status,j.result_json,j.created_at,j.finished_at,j.task_revision "
        "FROM goal_attempts a JOIN jobs j ON j.id=a.job WHERE a.goal=? AND a.name=? AND j.task_id=? "
        "ORDER BY a.rowid DESC LIMIT 2", (q["id"], item["name"], item["task"]))
    if len(attempts) != 2:
        return ""
    current, prior = attempts
    if (current["job"] != item["job"] or prior["task_revision"] != current["task_revision"]
            or not prior["finished_at"] or prior["finished_at"] > current["created_at"]
            or not rt.db.one("SELECT 1 FROM events WHERE job_id=? AND kind='supervision_manual_continuation' "
                             "AND at<=?", (prior["job"], current["created_at"]))):
        return ""
    repo = rt.repo(q)
    if not repo or identity(repo)[1] != auth["work_branch"]:
        return ""
    tip = sha(repo, "HEAD")
    for attempt in attempts:
        if attempt["status"] != "succeeded" or diagnosis(rt.db, q, {"job": attempt["job"]}) != "criteria":
            return ""
        native = json.loads(attempt["result_json"])["native_evidence"]
        ref = commit_reference(repo, attempt["base"], {"evidence": [native]})
        if not ref or ref["head"] != tip:
            return ""
    return tip


def retained_delivery(rt,q,i,a):
    """Resolve only already-terminal, deterministic cards; never send, change a job, or skip uncertain effects."""
    if not any(sha_criterion(c) for c in a["criteria"]):return False
    if any(not sha_criterion(c) and c["kind"] not in ("git_changed","git_text") for c in a["criteria"]):return False
    auth=json.loads(q["authority"])
    if not auth.get("new_checkout") or not auth.get("work_branch"):return False
    j=rt.db.job(i["job"]) if i.get("job") else None
    if not j or j["status"] not in ("succeeded","failed"):return False
    if j["status"]=="failed":
        from .goal_recovery import diagnosis
        if diagnosis(rt.db,q,i)!="report":return False
    repo=rt.repo(q)
    if not repo or identity(repo)[1]!=auth["work_branch"]:return False
    for at in rt.db.rows("SELECT a.job,a.base FROM goal_attempts a JOIN jobs j ON j.id=a.job "
                         "WHERE a.goal=? AND a.name=? AND j.task_id=? AND j.status='succeeded' ORDER BY a.rowid DESC",
                         (q["id"],a["id"],i["task"])):
        old=rt.db.job(at["job"]); target=json.loads(old["target_json"])
        if target.get("goal")!=q["id"] or target.get("session") not in ("",q["session"]):continue
        closure=rt.new_acp.reconcile(q,old)
        if not closure:continue
        ref=commit_reference(repo,at["base"],closure["receipt"])
        # Don't recover an older delivery if the writer branch has since moved.
        if not ref or sha(repo,"HEAD")!=ref["head"] or not scoped_paths(repo,at["base"],ref["head"],auth.get("allowed_paths",[])):continue
        proof={}
        for n,c in enumerate(a["criteria"]):
            one={**ref,"receipt":closure["receipt_sha256"]} if sha_criterion(c) else git_proof(repo,at["base"],ref["head"],c)
            if not one:break
            proof[str(n)]=one
        if len(proof)==len(a["criteria"]):
            return rt.goals.outcome(q["id"],a,i["job"],proof,[],ref["head"],rechecked=(i["state"],at["job"]))
    return False
