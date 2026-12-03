"""Pure schedule arithmetic. No clock, no I/O: every function takes the instants it needs.

Policy (applied here, not delegated to any library):
- once:     a single instant.
- interval: absolute UTC steps anchored at start (start + k*interval). "Every 24 h" drifts in local time across DST.
- daily:    local wall-clock times in an explicit IANA zone ("every day at 09:00" stays at 09:00 local).
  * A repeated local hour (DST fall-back) fires once, at its first appearance (fold=0).
  * A non-existent local hour (DST spring-forward) does not fire; it is reported as a gap so the caller can log it.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc
KINDS = ("once", "interval", "daily")
MAX_DAYS_SCAN = 3700


class SpecError(ValueError):
    pass


@dataclass(frozen=True)
class Spec:
    kind: str
    tz: str
    start_utc: float               # once: the instant; interval: anchor; daily: first applicable instant
    end_utc: float | None = None
    interval_s: int | None = None
    times: tuple[str, ...] = ()    # "HH:MM", daily only
    weekdays: tuple[int, ...] = ()  # 0=Monday … 6=Sunday; empty = every day
    grace_s: int = 900

    def zone(self) -> ZoneInfo:
        return zone(self.tz)

    def to_json(self) -> str:
        d = asdict(self)
        d["times"], d["weekdays"] = list(self.times), list(self.weekdays)
        return json.dumps(d, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> "Spec":
        d = json.loads(raw)
        d["times"], d["weekdays"] = tuple(d.get("times", ())), tuple(d.get("weekdays", ()))
        return cls(**d)

    def validate(self) -> "Spec":
        if self.kind not in KINDS:
            raise SpecError("Tipo de programación desconocido")
        zone(self.tz)
        if self.end_utc is not None and self.end_utc <= self.start_utc:
            raise SpecError("El fin debe ser posterior al inicio")
        if self.kind == "interval" and not (self.interval_s and self.interval_s > 0):
            raise SpecError("Intervalo no válido")
        if self.kind == "daily":
            if not self.times:
                raise SpecError("Indica al menos una hora")
            for t in self.times:
                parse_hhmm(t)
            if any(w not in range(7) for w in self.weekdays):
                raise SpecError("Día de la semana no válido")
        if self.grace_s < 0:
            raise SpecError("Tolerancia no válida")
        return self


@dataclass(frozen=True)
class Candidate:
    utc: float          # key instant (for a gap: where fold=0 maps the missing wall time)
    local: str          # wall-clock label in the schedule zone
    exists: bool = True  # False => non-existent local time (DST gap): never fires


def zone(name: str) -> ZoneInfo:
    if not name or "/" not in name and name != "UTC":
        raise SpecError("Zona horaria IANA no válida (p. ej. Europe/Madrid)")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise SpecError(f"Zona horaria IANA desconocida: {name}")


def parse_hhmm(s: str) -> time:
    try:
        h, m = s.strip().split(":")
        return time(int(h), int(m))
    except ValueError:
        raise SpecError(f"Hora no válida: {s!r} (usa HH:MM)")


def local_label(utc: float, tz: str) -> str:
    return datetime.fromtimestamp(utc, UTC).astimezone(zone(tz)).strftime("%Y-%m-%d %H:%M %Z")


def wall_to_utc(naive: datetime, tz: str) -> tuple[float, bool]:
    """(instant, exists). Ambiguous wall times resolve to their first appearance (fold=0)."""
    z = zone(tz)
    aware = naive.replace(tzinfo=z, fold=0)
    back = aware.astimezone(UTC).astimezone(z).replace(tzinfo=None)
    return aware.timestamp(), back == naive


def parse_local(value: str, tz: str) -> float:
    """'YYYY-MM-DDTHH:MM' wall time in tz -> UTC instant. Rejects non-existent wall times."""
    try:
        naive = datetime.fromisoformat(value.strip())
    except ValueError:
        raise SpecError(f"Fecha/hora no válida: {value!r}")
    if naive.tzinfo is not None:
        raise SpecError("Indica la fecha en hora local de la zona elegida, sin desfase")
    utc, exists = wall_to_utc(naive, tz)
    if not exists:
        raise SpecError(f"{value} no existe en {tz} (cambio de hora)")
    return utc


def candidates(spec: Spec, after: float) -> Iterator[Candidate]:
    """Candidates with utc > after, in order, never past end_utc. Gaps are yielded with exists=False."""
    end = spec.end_utc if spec.end_utc is not None else math.inf
    if spec.kind == "once":
        if after < spec.start_utc <= end:
            yield Candidate(spec.start_utc, local_label(spec.start_utc, spec.tz))
        return
    if spec.kind == "interval":
        iv = spec.interval_s
        k = 0 if after < spec.start_utc else math.floor((after - spec.start_utc) / iv) + 1
        while True:
            t = spec.start_utc + k * iv
            if t > end:
                return
            if t > after:
                yield Candidate(t, local_label(t, spec.tz))
            k += 1
    z = spec.zone()
    times = sorted({parse_hhmm(t) for t in spec.times})
    lo = max(after, spec.start_utc - 1e-6)
    d: date = datetime.fromtimestamp(lo, UTC).astimezone(z).date() - timedelta(days=1)
    for _ in range(MAX_DAYS_SCAN):
        if spec.weekdays and d.weekday() not in spec.weekdays:
            d += timedelta(days=1)
            continue
        day = []
        for tm in times:
            naive = datetime.combine(d, tm)
            utc, exists = wall_to_utc(naive, spec.tz)
            label = naive.strftime("%Y-%m-%d %H:%M") + (" (inexistente)" if not exists else
                                                          " " + datetime.fromtimestamp(utc, UTC).astimezone(z).strftime("%Z"))
            day.append(Candidate(utc, label, exists))
        # A gap time maps (fold=0) onto a later real instant of the same day; keys must stay unique and
        # ordered, so a real time wins that instant and the gap is not reported separately.
        real = {c.utc for c in day if c.exists}
        seen: set[float] = set()
        for c in sorted(day, key=lambda c: (c.utc, not c.exists)):
            if c.utc in seen or (not c.exists and c.utc in real):
                continue
            seen.add(c.utc)
            if c.utc <= after or c.utc < spec.start_utc:
                continue
            if c.utc > end:
                return
            yield c
        d += timedelta(days=1)


def first_after(spec: Spec, after: float) -> Candidate | None:
    return next(candidates(spec, after), None)


def due_between(spec: Spec, start_inclusive: float, now: float, cap: int = 100_000) -> tuple[list[Candidate], int]:
    """Candidates with start_inclusive <= utc <= now. Returns (kept, dropped) where, for long interval
    backlogs, only the last `cap` candidates are materialised and the rest are counted."""
    if spec.kind == "interval" and now >= start_inclusive:
        iv = spec.interval_s
        k0 = max(0, math.ceil((start_inclusive - spec.start_utc) / iv - 1e-9))
        end = min(now, spec.end_utc if spec.end_utc is not None else math.inf)
        k1 = math.floor((end - spec.start_utc) / iv + 1e-9)
        if k1 < k0:
            return [], 0
        total = k1 - k0 + 1
        ks = range(max(k0, k1 - cap + 1), k1 + 1)
        return [Candidate(spec.start_utc + k * iv, local_label(spec.start_utc + k * iv, spec.tz)) for k in ks], total - len(ks)
    out = []
    for c in candidates(spec, start_inclusive - 1e-6):
        if c.utc > now:
            break
        out.append(c)
    return out, 0


def preview(spec: Spec, now: float, n: int = 5) -> list[dict]:
    """Next candidates from now (gaps included and flagged) for display before activation."""
    out = []
    after = now - (spec.grace_s if spec.kind == "once" else 0)
    for c in candidates(spec, after - 1e-6):
        out.append({"utc": c.utc, "local": c.local, "exists": c.exists,
                    "late": c.utc < now, "utc_label": datetime.fromtimestamp(c.utc, UTC).strftime("%Y-%m-%d %H:%M UTC")})
        if len(out) >= n:
            break
    return out


def describe(spec: Spec) -> str:
    if spec.kind == "once":
        return f"Una vez: {local_label(spec.start_utc, spec.tz)}"
    if spec.kind == "interval":
        s = spec.interval_s
        unit = (f"{s // 86400} d" if s % 86400 == 0 else f"{s // 3600} h" if s % 3600 == 0 else f"{s // 60} min")
        return f"Cada {unit} (intervalo fijo desde {local_label(spec.start_utc, spec.tz)})"
    names = "lun mar mié jue vie sáb dom".split()
    days = "todos los días" if not spec.weekdays else ", ".join(names[w] for w in sorted(spec.weekdays))
    return f"{days} a las {', '.join(sorted(spec.times))} ({spec.tz})"
