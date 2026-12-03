"""Object-shaped retained execution metadata for read views, never engine inputs."""
from __future__ import annotations

import json


def read_object(raw):
    """Return (object, unknown), keeping absence distinct from unreadable data.

    Does not validate or repair the nested receipt/decision contract, nor change
    dispatch, acceptance or decision resolution. Never pass the fallback to them.
    """
    if raw is None or raw == '':
        return {}, False
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            return value, False
    except (ValueError, TypeError, RecursionError):
        pass
    return {}, True


def read_target(raw):
    """A view-only target. Unknown must not become a managed destination."""
    if raw is None or raw == '':
        return {'mode': 'managed'}, False  # genuine legacy absence only
    target, unknown = read_object(raw)
    mode = target.get('mode', 'managed')
    if unknown or not isinstance(mode, str) or mode not in ('managed', 'pinned', 'control', 'remote_machine'):
        return {'mode': 'unknown'}, True
    return {**target, 'mode': mode}, False


def read_job_target(db, job):
    """Recognize a goal target only when the retained attempt belongs to this ticket."""
    raw = job["target_json"]
    target, unknown = read_target(raw)
    if not unknown:
        return target, False
    saved, _ = read_object(raw)
    if saved.get("mode") != "goal_acp":
        return target, True
    if not all(isinstance(saved.get(k), str) for k in ("goal", "machine", "session")):
        return target, True
    row = db.one(
        "SELECT g.id,g.machine,g.session,a.name FROM goal_attempts a "
        "JOIN goals g ON g.id=a.goal JOIN goal_items i ON i.goal=g.id AND i.name=a.name "
        "WHERE a.job=? AND i.task=? AND g.id=? AND g.machine=? AND g.project=? AND g.agent=?",
        (job["id"], job["task_id"], saved["goal"], saved["machine"], job["project_id"], job["agent_id"]),
    )
    if not row or (saved["session"] and saved["session"] != row["session"]):
        return target, True
    return dict(mode="goal_acp", goal=row["id"], machine=row["machine"],
                session=row["session"], item=row["name"]), False


def read_intents(rows):
    """Keep state/time/kind but never render uninterpretable detail bytes."""
    out = []
    for row in rows:
        detail, unknown = read_object(row['detail_json'])
        unknown = unknown or row['detail_json'] is None or row['detail_json'] == ''
        out.append({'kind': row['kind'], 'state': row['state'], 'detail': detail,
                    'detail_unknown': unknown, 'updated_at': row['updated_at']})
    return out
