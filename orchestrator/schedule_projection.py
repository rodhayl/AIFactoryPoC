"""Read retained schedule arithmetic conservatively, without changing it or the clock."""
from __future__ import annotations

import json
import math

from .timing import Spec, candidates, local_label

UNREADABLE = 'Horario no interpretable: revisa los datos conservados.'


def read_spec(raw: str) -> Spec | None:
    """Return a usable read model, or unknown. Never replace damaged data with defaults.

    Validation is local to presentation: it cannot advance, repair or disable a
    schedule. No form-level minimum interval, quota or other policy is imposed.
    """
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        for key in ('kind', 'tz'):
            if not isinstance(data.get(key), str):
                return None
        for key in ('start_utc', 'end_utc', 'interval_s', 'grace_s'):
            value = data.get(key, 900 if key == 'grace_s' else None)
            if value is None and key in ('end_utc', 'interval_s'):
                continue
            if type(value) not in (int, float) or not math.isfinite(value):
                return None
        for key, item_type in (('times', str), ('weekdays', int)):
            value = data.get(key, [])
            if not isinstance(value, list) or any(type(item) is not item_type for item in value):
                return None
        spec = Spec.from_json(raw).validate()
        # Rendering uses local dates too; nonrepresentable stored timestamps
        # must not take down the healthy records beside them.
        local_label(spec.start_utc, spec.tz)
        if spec.end_utc is not None:
            local_label(spec.end_utc, spec.tz)
        return spec
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError, OSError, RecursionError):
        return None


def project(spec: Spec, after: float, *, limit: int, until: float | None = None):
    """Materialize an existing view's prefix, or explicitly mark it unknown.

    This is not clock arithmetic or a new scheduling policy. The caller retains
    its existing display size/window. A failed projection discards its partial
    prefix, never mislabels arithmetic failure as normal end-of-schedule.
    """
    out = []
    try:
        if spec.kind == 'interval' and after >= spec.start_utc:
            # candidates increments k until it advances. With a retained tiny
            # interval float rounding can prevent that loop from making progress.
            # Detect the arithmetic condition, not an arbitrary minimum interval.
            k = math.floor((after - spec.start_utc) / spec.interval_s) + 1
            if spec.start_utc + k * spec.interval_s <= after:
                return [], False, True
        for candidate in candidates(spec, after):
            if until is not None and candidate.utc >= until:
                break
            if out and candidate.utc <= out[-1].utc:
                return [], False, True
            if len(out) >= limit:
                return out, True, False
            out.append(candidate)
            if until is None and len(out) >= limit:
                break
    except (ArithmeticError, ValueError, TypeError, OSError):
        return [], False, True
    return out, False, False
