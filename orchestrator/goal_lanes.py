"""Opt-in local writers. Unknown scope, session, checkout or base keeps project exclusivity."""

import hashlib, json
from pathlib import Path
from .goal_git import identity
from .goals import branch, need


def certified(cfg):
    if not cfg or not getattr(cfg, "isolated_branch", ""):
        return None
    try:
        common, current = identity(cfg.project_path)
        if current != branch(cfg.isolated_branch) or not cfg.thread_id:
            return None
        # Branch and extra resources are machine-owned declarations, never request fields.
        return (
            common,
            str(Path(cfg.project_path).resolve()),
            current,
            cfg.thread_id,
            tuple(cfg.shared_resources),
        )
    except (OSError, ValueError):
        return None


def first_use(manager, job):
    """Certify a machine-configured new-session lane, never request-supplied paths.

    The checkout, branch and provider alias are reserved BEFORE session/new. The
    stable intent key never pretends to be a provider session. After creation
    the provider ID is also checked against other established identities.
    """
    service = getattr(manager.db, "goal_acp", None)
    if not service:
        return None
    q, cfg, _ = service.context(job)  # rechecks immutable goal/agent/checkout binding
    cwd = str(Path(cfg.goal_new_checkout).resolve())
    common, current = identity(cwd)
    if (current != branch(cfg.goal_new_branch) or not cfg.acp
            or (cfg.project_id, cfg.agent_id) != (job["project_id"], job["agent_id"])):
        return None
    return (common, cwd, current, ("new-goal", q["id"]), tuple(cfg.shared_resources),
            str(Path(cfg.acp).resolve()), q["session"], True)


def owner_details(r):
    # Older fixed-session lane tuples carry the real session in position 3.
    return (r[5], r[6], r[7]) if len(r) > 5 else ("", r[3], False)


def distinct(a, b):
    if not a or not b:
        return False
    alias_a, session_a, fresh_a = owner_details(a)
    alias_b, session_b, fresh_b = owner_details(b)
    return (
        a[0] == b[0] and all(a[n] != b[n] for n in (1, 2, 3))
        and not set(a[4]).intersection(b[4])
        and not (session_a and session_a == session_b)
        # A fresh identity is not a licence to overlap two writers through
        # the same provider profile before it assigns the new session ID.
        and not ((fresh_a or fresh_b) and alias_a and alias_a == alias_b)
    )


def lane(manager, job, *, for_resources=False):
    from .goal_cycles import for_job
    if not for_resources and for_job(manager.db, job):
        return None  # The cycle always takes the ordinary exclusive project reservation.
    try:
        target = json.loads(job["target_json"])
        if target.get("mode") == "goal_acp":
            return first_use(manager, job)
        dest = manager.db.remote_target(job)
        if not dest:
            return None
        rt = manager.local_runtime(dest["machine_id"])
        if not rt or any(
            dest[k] != getattr(rt.config, k)
            for k in ("project_id", "agent_id", "thread_id")
        ):
            return None
        r = certified(rt.config)
        native = getattr(rt.config, "acp", "")
        return (*r, str(Path(native).resolve()) if native else "", r[3], False) if r else None
    except (ValueError, KeyError, IndexError, TypeError, OSError):
        return None


def resources(manager, job):
    r = lane(manager, job, for_resources=True)
    if not r:
        return None

    def key(*v):
        return hashlib.sha256(json.dumps(v).encode()).hexdigest()

    from .goal_cycles import for_job
    project = (f"project:{job['project_id']}",) if for_job(manager.db, job) else ()
    return project + tuple(
        "scope:" + key(kind, item)
        for kind, item in [("cwd", r[1]), ("branch", [r[0], r[2]]), ("session", r[3])]
        + [("shared", s) for s in r[4]]
    )
