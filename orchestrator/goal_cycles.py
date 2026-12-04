"""Opt-in local test policy for an approved goal. The goal queue owns every edit."""
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import time

from .db import EVENT_MESSAGE_LIMIT
from .goal_checks import strict_json, within
from .goal_commit import commit_reference
from .goal_git import ancestor, file_bytes, git, git_proof, identity, sha
from .goals import GoalError, branch, digest, enc, need, path

MAX_CORRECTIONS = 2
CHECK_EVENT = "goal_cycle_test"
KINDS = {"git_commit", "git_changed", "git_text"}


def profiles(rows):
    result = {}
    need(isinstance(rows, list), "Configuración de pruebas locales inválida.")
    for row in rows:
        need(isinstance(row, dict) and set(row) == {"project", "test", "sha256", "inputs", "cases"},
             "Indica proyecto, prueba fijada, rutas de entrada y casos.")
        project = row["project"]
        need(isinstance(project, str) and project and project not in result, "Proyecto de prueba duplicado o vacío.")
        test = path(row["test"])
        need(test.endswith(".py") and re.fullmatch("[0-9a-f]{64}", str(row["sha256"])),
             "Se requiere una prueba Python con SHA-256 fijado por el operador.")
        for field in ("inputs", "cases"):
            v = row[field]
            need(isinstance(v, list) and 1 <= len(v) <= 32 and all(isinstance(s, str) for s in v)
                 and len(set(v)) == len(v), "Lista de archivos o casos inválida.")
        inputs = [path(v) for v in row["inputs"]]
        need(test not in inputs and all(re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", k) for k in row["cases"]),
             "Separa la prueba de las entradas y asigna un identificador a cada caso.")
        # Leave space for the commit, receipt, job, suite and attempt in the event.
        need(len(enc(dict.fromkeys(row["cases"], False))) + 400 < EVENT_MESSAGE_LIMIT,
             "Los identificadores de los casos exceden el tamaño del registro de pruebas.")
        result[project] = dict(row)
    return result


def writer_identity(local):
    config = local.config if local else None
    need(config and config.enabled and config.dispatch_enabled and config.handoff_confirmed
         and config.native_endpoint and not config.acp,
         "Se requiere un ejecutor nativo local habilitado con sesión y permisos existentes.")
    need(not config.shared_resources or config.isolated_branch,
         "Los recursos compartidos requieren un checkout con reservas verificables.")
    return digest([config.isolated_branch, config.machine_id, config.project_id, config.agent_id, config.thread_id,
                   config.project_path, config.native_endpoint, list(config.shared_resources)])


def eligibility(rt, q, plan):
    """Read-only preconditions shared by the draft and the approval transaction."""
    auth = json.loads(q["authority"])
    policy = getattr(rt.cfg, "goal_cycle_tests", {}).get(q["project"])
    need(policy, "Falta una prueba autorizada para este proyecto.")
    need(not auth.get("one_attempt") and auth.get("autonomy") != "yolo",
         "La modalidad de este borrador requiere aprobación manual del plan con continuaciones.")
    need(q["session"] and not auth.get("new_checkout"), "Se requiere una sesión local ya vinculada.")
    need(not any(auth.get(k) for k in ("destination", "channel", "owner", "delivery_only")),
         "Este modo requiere una entrega de código sin integración automática.")
    need(not auth.get("workflow") and not auth.get("ordinary_job"), "Se requiere un plan libre de Objetivos supervisados.")
    need(not auth.get("idle_advice"), "El consejo de modelo en segundo plano es incompatible con el ciclo.")
    need(not auth.get("allowed_directories"), "Autoriza archivos concretos para el ciclo.")
    repo = rt.repo(q)
    need(repo, "El ejecutor debe tener un checkout local verificable.")
    writer = writer_identity(rt.remotes.local_runtime(q["machine"]))
    common, work = identity(repo)
    need(work == branch(auth["work_branch"]) and work not in ("main", "master"),
         "La rama de trabajo aprobada cambió.")
    configured_branch = rt.remotes.local_runtime(q["machine"]).config.isolated_branch
    need(not configured_branch or configured_branch == work, "La rama ya no coincide con la reserva del proyecto.")
    allowed = auth.get("allowed_paths", [])
    need(allowed and not within(policy["test"], allowed)
         and all(p in policy["inputs"] for p in allowed), "Elige archivos autorizados de la prueba; protege su referencia.")
    need(all(c["kind"] in KINDS and (not c.get("path") or c["path"] in allowed)
             for task in plan for c in task["criteria"]), "El piloto requiere criterios Git verificables en los archivos aprobados.")
    need(all(os.access(x, os.X_OK) for x in ("/usr/bin/bwrap", "/usr/bin/prlimit", "/usr/bin/python3.12")),
         "Falta el ejecutor aislado registrado.")
    base = sha(repo, "HEAD")
    script = file_bytes(repo, base, policy["test"])
    need(script is not None and hashlib.sha256(script).hexdigest() == policy["sha256"],
         "La prueba del proyecto no coincide con su referencia autorizada.")
    return {**policy, "writer": writer, "base": base, "checkout": str(repo), "common": common, "branch": work}


def approved(rt, q, plan, form):
    candidate = eligibility(rt, q, plan)
    policy = rt.cfg.goal_cycle_tests[q["project"]]
    need(digest(policy) == form.get("cycle_profile"), "La prueba autorizada cambió.")
    need(candidate["writer"] == form.get("cycle_writer"), "El ejecutor o sus recursos cambiaron desde la vista previa.")
    need(not form.get("one_attempt"), "La revisión manual por intento impide el ciclo.")
    need(form.get("cycle_cost") == "uncapped", "El ejecutor no acredita un tope monetario exigible.")
    minutes = str(form.get("cycle_minutes", ""))
    need(minutes.isascii() and minutes.isdecimal() and len(minutes) <= 4 and 1 <= int(minutes) <= 1440,
         "Indica un plazo de 1 a 1440 minutos.")
    sandbox_probe()
    from .goal_cycle_commit import clean_base
    clean_base(rt.repo(q))
    return dict(candidate, commit_owner="aio", deadline=time.time() + 60 * int(minutes), cost="uncapped", plan=digest(plan))


def card_limit(auth):
    return min(MAX_CORRECTIONS, auth.get("max_followups", MAX_CORRECTIONS))


def card_remaining(auth, attempt, shared):
    return max(0, min(shared, card_limit(auth) - max(0, attempt - 1)))


def limit_reason(auth, item, shared):
    if card_remaining(auth, item["attempt"], shared):
        return ""
    if shared <= 0:
        return "Presupuesto de dos correcciones compartidas agotado."
    return f"{item['name']}: agotado el límite de {card_limit(auth)} correcciones por tarjeta."



def remaining(db, goal):
    # Attempts and card admissions commit together, including after process restart.
    used = db.one("SELECT count(*)-count(DISTINCT name) FROM goal_attempts WHERE goal=?", (goal,))[0]
    return MAX_CORRECTIONS - used


def stop(db, goal, reason):
    db.conn().execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", ("cycle-stop:"+goal, reason))


def stopped(db, goal):
    row = db.one("SELECT value FROM settings WHERE key=?", ("cycle-stop:"+goal,))
    return row[0] if row else ""


def gate(cfg, db, q, cycle):
    reason = stopped(db, q["id"])
    if reason:
        return reason
    if q["paused"] or db.paused():
        return "Pausa del operador."
    if time.time() >= cycle["deadline"]:
        return "Plazo para nuevos envíos agotado."
    current = getattr(cfg, "goal_cycle_tests", {}).get(q["project"])
    if not current or any(current.get(k) != cycle.get(k) for k in ("project","test","sha256","inputs","cases")):
        return "La prueba del proyecto está desactivada o cambió su autorización."
    if digest(json.loads(q["plan"])) != cycle["plan"]:
        return "La revisión aprobada del plan cambió."
    return ""


def for_job(db, job):
    if db is None or "dedup_key" not in job.keys() or not str(job["dedup_key"]).startswith("goal:"):
        return None
    q = db.one("SELECT g.* FROM goals g JOIN goal_attempts a ON a.goal=g.id WHERE a.job=?", (job["id"],))
    return q if q and json.loads(q["authority"]).get("cycle") else None


def isolated_result(root, *, timeout=20):
    command = ["/usr/bin/prlimit", "--cpu=15", "--as=536870912", "--fsize=1048576", "--nofile=64",
               "--", "/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
               "--cap-drop", "ALL", "--clearenv", "--ro-bind", "/usr", "/usr",
               "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
               "--dev", "/dev", "--size", "33554432", "--tmpfs", "/tmp",
               "--ro-bind", str(root/"inputs"), "/input", "--ro-bind", str(root/"verify.py"), "/verify.py",
               "--chdir", "/input", "--", "/usr/bin/python3.12", "-I", "-B", "-S", "/verify.py"]
    with tempfile.TemporaryFile() as output:
        try:
            finished = subprocess.run(command, env={}, stdin=subprocess.DEVNULL, stdout=output,
                                      stderr=subprocess.DEVNULL, timeout=timeout)
            output.seek(0)
            raw = output.read(8193)
            return strict_json(raw.decode()) if finished.returncode == 0 and len(raw) <= 8192 else None
        except (OSError, ValueError, subprocess.TimeoutExpired, RecursionError):
            return None


def sandbox_probe():
    with tempfile.TemporaryDirectory(prefix="aio-goal-probe-") as directory:
        root = Path(directory)
        (root / "inputs").mkdir()
        (root / "verify.py").write_text("print('true')\n")
        need(isolated_result(root, timeout=2) is True, "El ejecutor no pudo iniciar la prueba aislada en este host.")


def start_version(db, q, repo, cycle):
    """Only the approved base or the last observed candidate can receive another edit."""
    need(repo and str(repo) == cycle["checkout"] and identity(repo) == (cycle["common"], cycle["branch"]),
         "Cambió la identidad de la rama o del checkout.")
    last = db.one("SELECT e.message,i.result FROM events e JOIN goal_attempts a ON a.job=e.job_id "
                  "JOIN goal_items i ON i.goal=a.goal AND i.name=a.name "
                  "WHERE a.goal=? AND e.kind=? ORDER BY e.id DESC LIMIT 1", (q["id"], CHECK_EVENT))
    expected = cycle["base"]
    if last:
        check = strict_json(last[0])
        need(isinstance(check, dict) and valid_cases(check.get("cases"), cycle)
             and check == strict_json(last[1]).get("test") and check["suite"] == cycle["sha256"],
             "La comprobación conservada ya no coincide con la tarjeta.")
        expected = check["head"]
    need(sha(repo, "HEAD") == expected, "La rama avanzó fuera del intento comprobado; revisa la versión.")
    if cycle.get("commit_owner") == "aio":
        from .goal_cycle_commit import clean_base
        clean_base(repo)
    return expected


def run_test(repo, head, cycle):
    """Run only the pinned project verifier; its input is a bounded set of immutable Git blobs."""
    suite = file_bytes(repo, head, cycle["test"])
    need(suite is not None and hashlib.sha256(suite).hexdigest() == cycle["sha256"],
         "La prueba de referencia cambió; se requiere al operador.")
    with tempfile.TemporaryDirectory(prefix="aio-goal-check-") as directory:
        root = Path(directory)
        fixtures = root/"inputs"
        fixtures.mkdir()
        (root/"verify.py").write_bytes(suite)
        for rel in cycle["inputs"]:
            raw = file_bytes(repo, head, rel)
            need(raw is not None, "Falta una entrada regular de la prueba aislada: " + rel)
            dest = fixtures/rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        data = isolated_result(root)
    need(valid_cases(data, cycle),
         "Falta un resultado verificable del ejecutor aislado; concilia la prueba del mismo intento.")
    return data


def valid_cases(data, cycle):
    return (isinstance(data, dict) and set(data) == set(cycle["cases"])
            and all(type(value) is bool for value in data.values()))


def verification_exhausted(db, q, job):
    reason = "Dos comprobaciones sin resultado atribuible. El operador debe revisar el intento original."
    with db.tx() as tx:
        changed = tx.execute("UPDATE goal_items SET state='stalled',note=? WHERE goal=? AND job=? AND state='running' "
                             "AND NOT EXISTS (SELECT 1 FROM events WHERE job_id=? AND kind=?)",
                             (reason, q["id"], job["id"], job["id"], CHECK_EVENT))
        if changed.rowcount:
            stop(db, q["id"], reason)


def assess(rt, q, item, task, job, closure, base):
    cycle = json.loads(q["authority"])["cycle"]
    repo = rt.repo(q)
    need(repo and str(repo) == cycle["checkout"] and identity(repo) == (cycle["common"],cycle["branch"]),
         "Cambió la identidad de la rama o del checkout.")
    from .goal_cycle_commit import terminal_delivery
    if not terminal_delivery(rt, q, job, closure):
        stop(rt.db, q["id"], "Retorno técnico fallido; el operador debe revisar el intento original.")
        raise GoalError("Retorno técnico fallido; se conserva el intento original.")
    if job["status"] == "failed":
        # A previous version stopped before checking this completed file delivery.
        # Retain its failed receipt; clear only that obsolete derived diagnostic.
        with rt.db.tx() as tx:
            if not tx.execute("SELECT 1 FROM events WHERE job_id=? AND kind='goal_cycle_report_invalid'", (job["id"],)).fetchone():
                rt.db.event(job["id"], "goal_cycle_report_invalid", enc(dict(receipt=closure["receipt_sha256"],
                    note="Informe inválido conservado; los archivos se comprueban de forma independiente.")), tx)
            tx.execute("DELETE FROM settings WHERE key=? AND value=?", ("cycle-stop:"+q["id"],
                "Retorno técnico fallido; el operador debe revisar el intento original."))
    if cycle.get("commit_owner") == "aio":
        from .goal_cycle_commit import record
        ref = record(rt, q, item, job, closure, base)
    else:  # Existing approvals retain their original delivery contract.
        ref = commit_reference(repo, base, closure["receipt"])
    need(ref, "Falta el SHA atribuible al recibo terminal; se comprueba de nuevo el mismo intento.")
    head = ref["head"]
    allowed = json.loads(q["authority"])["allowed_paths"]
    need(ancestor(repo, cycle["base"], head) and sha(repo, "HEAD") == head,
         "El commit no coincide con la versión aprobada.")
    paths = git(repo, "log", "--format=", "--no-renames", "--name-only", "-z", "--full-history", "-m",
                cycle["base"] + ".." + head, "--", binary=True)
    need(set(paths.split(b"\0")) - {b""} <= {p.encode() for p in allowed},
         "El historial entregado contiene cambios fuera de las rutas aprobadas.")
    key = (job["id"], CHECK_EVENT)
    read_check = "SELECT message FROM events WHERE job_id=? AND kind=? ORDER BY id LIMIT 1"
    previous = rt.db.one(read_check, key)
    expected = dict(head=head, receipt=closure["receipt_sha256"], suite=cycle["sha256"],
                    attempt=item["attempt"], job=job["id"])
    if not previous:
        wait_key = (CHECK_EVENT, job["id"])
        if time.monotonic() < rt.due.get(wait_key, 0):
            return
        # Pure verification can recover once. An interrupted writer is never restarted here.
        with rt.db.tx() as tx:
            runs = tx.execute("SELECT count(*) FROM events WHERE job_id=? AND kind='goal_cycle_check_started'",
                              (job["id"],)).fetchone()[0]
            if runs >= 2:
                verification_exhausted(rt.db, q, job)
                return
            rt.db.event(job["id"], "goal_cycle_check_started", enc(expected), tx)
        rt.due[wait_key] = time.monotonic() + 30
        try:
            result = dict(expected, cases=run_test(repo, head, cycle))
        except (ValueError, OSError, subprocess.SubprocessError):
            if runs == 1:
                verification_exhausted(rt.db, q, job)
                return
            raise
        with rt.db.tx() as tx:
            previous = tx.execute(read_check, key).fetchone()
            if not previous:
                rt.db.event(job["id"], CHECK_EVENT, enc(result), tx)
                previous = tx.execute(read_check, key).fetchone()
    check = strict_json(previous[0])
    need(isinstance(check, dict) and all(check.get(k) == v for k, v in expected.items())
         and valid_cases(check.get("cases"), cycle),
         "Falta la evidencia íntegra de la comprobación guardada.")
    proof = {}
    missing = []
    for n, criterion in enumerate(task["criteria"]):
        fact = ref if criterion["kind"] == "git_commit" else git_proof(repo, base, head, criterion)
        if fact:
            proof[str(n)] = dict(fact, receipt=closure["receipt_sha256"])
        else:
            missing.append(criterion["label"])
    missing.extend("Prueba pendiente: " + k for k,v in check["cases"].items() if not v)
    definitions = {t["id"]: t for t in json.loads(q["plan"])}
    for earlier in rt.goals.items(q["id"]):
        if earlier["state"] == "verified":
            initial = rt.db.one("SELECT base FROM goal_attempts WHERE job=?", (earlier["job"],))[0]
            for rule in definitions[earlier["name"]]["criteria"]:
                if rule["kind"] != "git_commit" and not git_proof(repo, initial, head, rule):
                    missing.append(earlier["name"] + ": " + rule["label"])
    proof["test"] = check
    with rt.db.tx():
        need(sha(repo, "HEAD") == head and identity(repo)[1] == cycle["branch"],
             "La rama cambió durante la comprobación; se conserva el resultado para el SHA probado.")
        if missing and not limit_reason(json.loads(q["authority"]), item, remaining(rt.db,q["id"])) and item["attempt"] > 1 and set(json.loads(item["cause"] or "[]")) <= set(missing):
            stop(rt.db, q["id"], "Se repite el fallo sin avance: " + ", ".join(missing))
        rt.goals.outcome(q["id"], task, job["id"], proof, missing, head)


def view(rt, q):
    cycle = json.loads(q["authority"]).get("cycle")
    if not cycle:
        return None
    checks = []
    damaged = False
    for row in rt.db.rows(
        "SELECT e.message FROM events e JOIN goal_attempts a ON a.job=e.job_id WHERE a.goal=? AND e.kind=? ORDER BY e.id",
        (q["id"], CHECK_EVENT)):
        try:
            check = strict_json(row[0])
            need(isinstance(check, dict) and valid_cases(check.get("cases"), cycle)
                 and check.get("suite") == cycle["sha256"], "Comprobación incompleta.")
            checks.append(check)
        except (ValueError, RecursionError):
            damaged = True
    limits = rt.reviewer.limits.status(q["project"])
    maximum = limits["policy"]["max_calls_day"]
    usage = rt.reviewer.limits.plan_usage(q["id"])
    auth = json.loads(q["authority"])
    shared = remaining(rt.db, q["id"])
    reason = gate(rt.cfg, rt.db, q, cycle)
    if not reason and q["state"] == "active":
        try:
            need(writer_identity(rt.remotes.local_runtime(q["machine"])) == cycle["writer"],
                 "Cambió la identidad del ejecutor autorizado.")
        except GoalError as exc:
            reason = str(exc)
    if not reason and q["state"] == "active":
        for item in rt.goals.items(q["id"]):
            if item["state"] == "stalled":
                reason = limit_reason(auth, item, shared) or item["note"]
                break
    if damaged:
        reason = "Historial de pruebas ilegible; el operador debe revisar el intento."
    available = {i["name"]: card_remaining(auth, i["attempt"], shared)
                 for i in rt.goals.items(q["id"]) if i["state"] not in ("verified", "stalled")}
    available_initial = rt.db.one("SELECT count(*) FROM goal_items WHERE goal=? AND attempt=0", (q["id"],))[0]
    return dict(checks=checks, initial=available_initial, shared=shared, per_card=card_limit(auth),
                remaining=min(shared, sum(available.values())) if q["state"] == "active" and not reason else 0,
                cards=available, deadline=cycle["deadline"], policy_revision=limits["policy"]["revision"],
                reason=reason, calls=None if maximum is None else max(0,maximum-limits["calls_today"]),
                unpriced=limits["unpriced_calls"], reserved=limits["reserved"], currency=limits["policy"]["currency"], usage=usage)
