"""Best-effort local advice for the next approved card while its prerequisite is running."""
import hashlib
import json
from pathlib import PurePosixPath

from .goal_checks import snapshot, within
from .goal_git import file_bytes
from .goals import digest
from .reviews import contains_secret
from .ticket_preparation import MODEL, _clean, _local_profile


def advice_key(goal, card):
    return "goal_advice_" + digest([goal["id"], goal["revision"], card])


def retained(db, goal, card):
    if not json.loads(goal["authority"]).get("idle_advice"):
        return ""
    row = db.one("SELECT e.message FROM events e JOIN goal_items i ON i.job=e.job_id "
                 "WHERE i.goal=? AND e.kind=? ORDER BY e.id DESC LIMIT 1",
                 (goal["id"], advice_key(goal,card)))
    return row[0] if row else ""


def change_source(repo, proof, allowed):
    """Only a named, verified, bounded text file at the revision for which AIO has proof."""
    name = proof.get("path") or proof.get("source")
    if not repo or not name or not within(name, allowed):
        return None
    p = PurePosixPath(name)
    if (p.suffix.lower() not in (".js",".ts",".html",".css",".py",".md") or
            any(part.startswith(".") for part in p.parts)):
        return None
    if proof.get("kind") in ("git_changed","git_text"):
        version = proof["head"]
        raw = file_bytes(repo, version, name, max_bytes=8192)
    elif proof.get("status") == "met" and proof.get("sha256"):
        version = proof["sha256"]
        raw = snapshot(repo,name,limit=8192)
        if hashlib.sha256(raw).hexdigest() != version:
            return None
    else:
        return None
    if not raw:
        return None
    content = raw.decode("utf-8")
    if contains_secret(content):
        return None
    return f"{name} @ {version}", content[:1600]


def prepare(rt, store, complete):
    db = rt.db
    if db.paused() or not rt.reviewer.allow_calls:
        return False
    for item in db.rows("SELECT i.name,i.job,i.goal FROM goal_items i JOIN goals g ON g.id=i.goal "
                        "JOIN jobs j ON i.job=j.id WHERE i.state='running' AND g.state='active' AND g.paused=0 "
                        "AND json_extract(g.authority,'$.idle_advice')=1 AND j.cancel_requested=0 "
                        "AND j.status NOT IN ('failed','succeeded','cancelled','uncertain','error')"):
        q = dict(rt.goals.get(item["goal"]))
        tasks = json.loads(q["plan"])
        items = {i["name"]:i for i in rt.goals.items(q["id"])}
        for task in tasks:
            if item["name"] not in task["after"] or items[task["id"]]["state"] != "waiting":
                continue
            key = advice_key(q,task)
            with db.tx() as tx:
                if tx.execute("SELECT 1 FROM goal_attempts a JOIN events e ON e.job_id=a.job "
                              "WHERE a.goal=? AND e.kind=?", (q["id"],key)).fetchone():
                    continue
                db.event(item["job"],key,"",tx)
            profile = store.profile(MODEL)
            if not _local_profile(profile) or profile["revision"] != q["profile_rev"]:
                return True
            credential = store.resolve_credential(profile)
            if not credential:
                return True
            sources = {"instructions":task["instructions"]}
            sources.update({f"criterion-{n}":c["label"] for n,c in enumerate(task["criteria"],1)})
            # Direct dependencies of this card and its running predecessor, scoped to the approved plan.
            preceding = set(task["after"]) | set(next(t["after"] for t in tasks if t["id"]==item["name"]))
            allowed = json.loads(q["authority"]).get("allowed_paths",[])
            for name in sorted(preceding):
                prior = items[name]
                if prior["state"] != "verified":
                    continue
                for proof in json.loads(prior["result"]).values():
                    found = change_source(rt.repo(q),proof,allowed)
                    if found:
                        ref, text = found
                        sources[f"{prior['job']} · {ref}"] = text
                        break
                if len(sources) > len(task["criteria"])+1:
                    break
            if contains_secret(sources) or credential in json.dumps(sources,ensure_ascii=False) or db.paused():
                return True
            from . import model_questions
            from .ticket_preparation import SYSTEM
            question = model_questions.pinned(q).get("idle")
            if question and credential in question:
                return True
            system = model_questions.compose(SYSTEM,question)
            raw = complete(credential,sources,system=system) if question else complete(credential,sources)
            advice = _clean(raw,sources,credential)
            if raw is not None:
                model_questions.record(db,q["project"],"idle",question,system,MODEL,q["id"],revision=q["revision"],job=item["job"])
            if advice:
                with db.tx() as tx:
                    fresh = rt.goals.get(q["id"])
                    waiting = tx.execute("SELECT state FROM goal_items WHERE goal=? AND name=?",
                                         (q["id"],task["id"])).fetchone()
                    if (fresh["revision"]==q["revision"] and fresh["state"]=="active" and not fresh["paused"]
                            and waiting and waiting[0]=="waiting" and not db.paused()):
                        tx.execute("UPDATE events SET message=? WHERE job_id=? AND kind=? AND message=''",
                                   (advice,item["job"],key))
            return True
    return False
