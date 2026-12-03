"""Last explicit, sanitized availability check for an unlinked ACP profile."""
import hashlib
import json
import math

from .remote_availability import ACP_DIAGNOSTICS


def observation_key(binding):
    target = [binding.machine_id, binding.project_id, binding.agent_id,
              binding.project_path, binding.acp]
    encoded = json.dumps(target, separators=(',', ':')).encode()
    return 'acp_profile_probe:' + hashlib.sha256(encoded).hexdigest()


def remember(db, binding, code, checked_at):
    if code not in ACP_DIAGNOSTICS:
        code = 'acp_unavailable'
    with db.tx() as conn:
        conn.execute('INSERT INTO settings(key,value) VALUES (?,?) '
                     'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (observation_key(binding), json.dumps({'code': code, 'checked_at': checked_at})))


def last_check(db, binding):
    if db is None or binding.thread_id:
        return None
    row = db.one('SELECT value FROM settings WHERE key=?', (observation_key(binding),))
    if row is None:
        return None
    try:
        record = json.loads(row['value'])
        checked_at = record['checked_at']
        if type(checked_at) in (float, int) and math.isfinite(checked_at) and checked_at > 0:
            return {'message': ACP_DIAGNOSTICS[record['code']], 'checked_at': checked_at}
    except (ValueError, TypeError, KeyError, OverflowError):
        pass
    return None
