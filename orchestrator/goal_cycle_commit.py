"""AIO records an authorized file delivery; the native writer never needs Git writes."""
import json
import hashlib
import os
import tempfile
from pathlib import Path

from .goal_checks import snapshot
from .goal_git import git, identity, sha
from .goals import enc, need

EDIT_EVENT = "goal_cycle_edit_base"
COMMIT_EVENT = "goal_cycle_commit"


def changed_paths(repo):
    raw = git(repo, "-c", "status.renames=false", "status", "--porcelain=v1", "-z",
              "--untracked-files=all", "--ignored", binary=True)
    return {entry[3:].decode() for entry in raw.split(b"\0") if entry}


def clean_base(repo):
    need(not changed_paths(repo), "El checkout debe estar limpio antes de autorizar o enviar una edición.")
    return sha(repo, "HEAD")


def candidate_tree(repo, base, allowed):
    """Snapshot regular authorized files; bypass hooks, filters and the writer's index."""
    need(changed_paths(repo) <= set(allowed), "Hay cambios fuera de las rutas aprobadas; AIO no registra el commit.")
    with tempfile.TemporaryDirectory(prefix="aio-cycle-index-") as temp:
        env = {"GIT_INDEX_FILE": str(Path(temp) / "index")}
        git(repo, "read-tree", base, env=env)
        for rel in allowed:
            raw = snapshot(repo, rel, limit=2*1024*1024)
            mode = "100755" if os.stat(Path(repo)/rel).st_mode & 0o111 else "100644"
            blob = git(repo, "hash-object", "-w", "--stdin", data=raw)
            git(repo, "update-index", "--add", "--cacheinfo", mode, blob, rel, env=env)
        return git(repo, "write-tree", env=env)


def terminal_delivery(rt, q, job, closure):
    """File verification may use a completed native turn despite an invalid report.

    This never changes the failed receipt or accepts the agent's declarations.
    Only the original local journal and an independently checked SHA are used.
    """
    if not closure.get("integrity"):
        return False
    if job["status"] == "succeeded":
        return True
    if job["status"] != "failed" or json.loads(q["authority"])["cycle"].get("commit_owner") != "aio":
        return False
    local = rt.remotes.local_runtime(q["machine"])
    if not local or local.binding.backend != "codex":
        return False
    remote = rt.remotes.queued_remote_job(q["machine"], job["id"])
    row = local.adapter.native._row(remote["id"])
    retained = local.journal.lookup(remote["id"])
    if not row or not retained or row["state"] != "RECONCILED" or retained["state"] != "RECONCILED":
        return False
    from .native_executor import canonical
    request = json.loads(retained["request_json"])
    expected = dict(request=request, endpoint=local.config.native_endpoint,
                    thread=q["session"], cwd=str(Path(rt.repo(q)).resolve()))
    if row["fingerprint"] != hashlib.sha256(canonical(expected)).hexdigest():
        return False
    native, result = json.loads(row["native_json"]), json.loads(row["result_json"])
    if (native.get("status") != "completed" or native.get("id") != row["turn_id"]
            or result.get("evidence") != closure["receipt"]["evidence"] or len(result.get("evidence", [])) != 1):
        return False
    report = json.loads(result["evidence"][0]["content"])["report"]
    return report.get("declared_outcome") is None and report.get("report_error") in (
        "FINAL_COUNT", "INVALID_REPORT", "INVALID_CRITERION")


def record(rt, q, item, job, closure, criterion_base):
    """Journal before CAS. Restart finishes the same commit, never another edit/send."""
    cycle = json.loads(q["authority"])["cycle"]
    allowed = json.loads(q["authority"])["allowed_paths"]
    repo = rt.repo(q)
    need(terminal_delivery(rt, q, job, closure), "Falta el retorno terminal íntegro del intento.")
    receipt = closure["receipt_sha256"]
    attempt = rt.db.one("SELECT base FROM goal_attempts WHERE goal=? AND name=? AND job=?",
                        (q["id"], item["name"], job["id"]))
    need(attempt and attempt[0] == criterion_base and item["job"] == job["id"], "El retorno no pertenece al intento de la tarjeta.")
    key = "cycle-commit:" + job["id"]
    # The existing DB writer transaction serializes recovery and grading of this attempt.
    with rt.db.tx() as tx:
        need(identity(repo) == (cycle["common"], cycle["branch"]), "Cambió el checkout o la rama autorizada.")
        start = tx.execute("SELECT message FROM events WHERE job_id=? AND kind=?",
                           (job["id"], EDIT_EVENT)).fetchone()
        need(start, "Falta la base registrada antes del envío; se conserva el intento.")
        base = json.loads(start[0])["head"]
        old = tx.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        intent = json.loads(old[0]) if old else None
        head = sha(repo, "HEAD")
        need(head in ({base, intent["head"]} if intent else {base}), "La base cambió fuera del intento; AIO no registra el commit.")
        index = git(repo, "write-tree")
        need(index in {git(repo, "rev-parse", base+"^{tree}"), git(repo, "rev-parse", head+"^{tree}")},
             "El índice cambió fuera de AIO; se conserva el intento.")
        tree = candidate_tree(repo, base, allowed)
        binding = dict(job=job["id"], attempt=item["attempt"], base=base, tree=tree, receipt=receipt)
        if intent:
            need(all(intent.get(k) == v for k,v in binding.items()), "El contenido o el retorno cambió desde el registro del intento.")
        else:
            need(tree != git(repo, "rev-parse", base+"^{tree}"), "El retorno no contiene cambios para registrar; se conserva el intento.")
            env = {k+suffix: value for k in ("GIT_AUTHOR", "GIT_COMMITTER")
                   for suffix,value in (("_NAME", "AIOrchestrator"), ("_EMAIL", "aio@localhost"),
                                        ("_DATE", f"@{int(job['created_at'])} +0000"))}
            message = f"AIO: authorized local delivery\n\nAttempt: {job['id']}\nReceipt-SHA256: {receipt}\n"
            committed = git(repo, "-c", "commit.gpgSign=false", "commit-tree", tree, "-p", base,
                            data=message.encode(), env=env)
            intent = dict(binding, head=committed)
            tx.execute("INSERT INTO settings(key,value) VALUES(?,?)", (key, enc(intent)))
    # The durable intent above precedes the only branch effect. CAS is recoverable.
    with rt.db.tx() as tx:
        need(identity(repo) == (cycle["common"], cycle["branch"]), "Cambió la rama antes de registrar la entrega.")
        need(candidate_tree(repo, base, allowed) == intent["tree"], "Los archivos cambiaron durante el registro.")
        current = sha(repo, "HEAD")
        need(current in (base, intent["head"]), "La rama cambió durante el registro.")
        if current == base:
            git(repo, "update-ref", "refs/heads/"+cycle["branch"], intent["head"], base)
        git(repo, "read-tree", intent["head"])
        need(not changed_paths(repo), "La entrega cambió después del commit; se conserva para revisión.")
        if not tx.execute("SELECT 1 FROM events WHERE job_id=? AND kind=?", (job["id"], COMMIT_EVENT)).fetchone():
            rt.db.event(job["id"], COMMIT_EVENT, enc(intent), tx)
    return dict(kind="git_commit", head=intent["head"], base=criterion_base,
                source=COMMIT_EVENT, owner="AIO", job=job["id"])
