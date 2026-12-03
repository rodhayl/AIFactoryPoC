"""Durable backoff for passive Herdr monitor reads, not for dispatch effects."""
from __future__ import annotations

import json
import math
import uuid
from dataclasses import dataclass

from .db import DB
from .herdr import HerdrError, HerdrTimeout, HerdrUnavailable


INVALID_DETAIL = "Estado de recuperación Herdr no válido; se conserva para conciliar"


class RecoveryStateError(ValueError):
    """Preserve invalid durable state rather than silently restarting its clock."""


@dataclass(frozen=True)
class Observation:
    raw: str | None
    failures: int = 0
    next_check: float = 0.0
    error: str | None = None


def _key(job_id: str) -> str:
    return 'herdr_monitor:' + job_id


def observe(db: DB, job_id: str) -> Observation:
    row = db.one('SELECT value FROM settings WHERE key=?', (_key(job_id),))
    if row is None:
        return Observation(None)
    return _decode(row['value'])


def _decode(raw: str) -> Observation:
    try:
        value = json.loads(raw)
        if not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] != 1:
            raise ValueError
        failures = value['failures']
        due, attempted = value['next_check'], value['last_attempt']
        if type(failures) is not int or failures < 0:
            raise ValueError
        if any(type(x) not in (int, float) or not math.isfinite(x) or x < 0 for x in (due, attempted)):
            raise ValueError
        error = value['error']
        if error not in (None, 'unavailable', 'timeout', 'response'):
            raise ValueError
        if (failures == 0) != (error is None) or (failures == 0 and due != 0):
            raise ValueError
        if not isinstance(value['generation'], str) or not value['generation']:
            raise ValueError
        return Observation(raw, failures, due, error)
    except (ValueError, TypeError, KeyError, OverflowError):
        raise RecoveryStateError(INVALID_DETAIL) from None


def _save(db: DB, job_id: str, prior: Observation, value: dict, at: float,
          event: tuple[str, str] | None, detail: str | None) -> bool:
    """One generation wins; late errors cannot replace newer successful evidence."""
    value = {'version': 1, **value, 'last_attempt': at, 'generation': uuid.uuid4().hex}
    with db.tx() as c:
        job = c.execute('SELECT status,status_detail FROM jobs WHERE id=?', (job_id,)).fetchone()
        if job is None or job['status'] in ('succeeded', 'failed', 'cancelled'):
            return False
        row = c.execute('SELECT value FROM settings WHERE key=?', (_key(job_id),)).fetchone()
        if (row['value'] if row else None) != prior.raw:
            # A valid reply can heal a concurrent failure, but cannot overwrite
            # another successful observation or any corrupt durable record.
            if value['error'] is not None or row is None:
                return False
            try:
                latest = _decode(row['value'])
            except RecoveryStateError:
                return False
            if latest.failures == 0:
                return False
            event = ('herdr_monitor_recovered', 'Lectura Herdr recuperada; cadencia normal restablecida')
            detail = 'Lectura Herdr recuperada; seguimiento del mismo encargo'
        c.execute('INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                  (_key(job_id), json.dumps(value, sort_keys=True)))
        if value['error'] is None and job['status_detail'] == INVALID_DETAIL:
            detail = 'Lectura Herdr recuperada; seguimiento del mismo encargo'
            event = ('herdr_monitor_recovered', 'Lectura Herdr recuperada; cadencia normal restablecida')
        if event:
            db.event(job_id, *event, c)
        if detail is not None:
            db.update_job(job_id, c, status_detail=detail)
    return True


def failed(db: DB, job_id: str, prior: Observation, error: HerdrError, *, at: float, interval: float) -> bool:
    category = ('unavailable' if isinstance(error, HerdrUnavailable) else
                'timeout' if isinstance(error, HerdrTimeout) else 'response')
    failures = prior.failures + 1
    # The existing first retry is three poll intervals. Thereafter reuse the
    # 64-interval ceiling used for the other passive return channels.
    delay = interval * min(3 * 2 ** min(prior.failures, 6), 64)
    detail = f'Lectura Herdr no disponible; próxima consulta en {delay:g} s, sin reenviar'
    event = (('herdr_monitor_error', 'Lectura Herdr fallida; recuperación pasiva sin reenviar')
             if prior.failures == 0 or prior.error != category else None)
    return _save(db, job_id, prior, {'failures': failures, 'next_check': at + delay, 'error': category},
                 at, event, detail)


def succeeded(db: DB, job_id: str, prior: Observation, *, at: float) -> bool:
    event = (('herdr_monitor_recovered', 'Lectura Herdr recuperada; cadencia normal restablecida')
             if prior.failures else None)
    return _save(db, job_id, prior, {'failures': 0, 'next_check': 0.0, 'error': None}, at, event,
                 'Lectura Herdr recuperada; seguimiento del mismo encargo' if prior.failures else None)


def invalid_notice(db: DB, job_id: str) -> None:
    """Deduplicate using current state; a late notice cannot replace a closure."""
    with db.tx() as c:
        job = c.execute('SELECT status,status_detail FROM jobs WHERE id=?', (job_id,)).fetchone()
        if (job is None or job['status'] in ('succeeded', 'failed', 'cancelled')
                or job['status_detail'] == INVALID_DETAIL):
            return
        db.event(job_id, 'herdr_monitor_invalid', INVALID_DETAIL, c)
        db.update_job(job_id, c, status_detail=INVALID_DETAIL)
