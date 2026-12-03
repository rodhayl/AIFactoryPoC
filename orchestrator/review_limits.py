"""Explicit admission limits for AIO-owned reviews, never external-agent control.

The monetary ledger records declared admission allowances, NOT provider invoices.
No prices, quotas, resource ceilings or automatic retries are inferred.
"""
import json
import math
import os
import re
import shutil
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation


class LimitError(ValueError):
    pass


INT_FIELDS = ("max_concurrent", "max_calls_day", "cooldown_429_s", "min_memory_mb", "min_disk_mb")
FIELDS = (*INT_FIELDS, "max_load_per_cpu", "currency", "daily_budget", "call_allowance")


def parse_policy(fields):
    if set(fields) - set(FIELDS):
        raise LimitError("Campos de límite desconocidos.")
    p = {}
    for key in INT_FIELDS:
        value = fields.get(key)
        if value in (None, ""):
            p[key] = None
        elif isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]{0,11}", str(value)):
            raise LimitError(f"{key}: usa un entero positivo o deja vacío.")
        else:
            p[key] = int(value)
    value = fields.get("max_load_per_cpu")
    if value in (None, ""):
        p["max_load_per_cpu"] = None
    else:
        try:
            n = float(value)
            if isinstance(value, bool) or not math.isfinite(n) or n <= 0:
                raise ValueError()
        except (ValueError, TypeError):
            raise LimitError("Carga máxima: usa un número positivo finito o deja vacío.") from None
        p["max_load_per_cpu"] = n
    p["currency"] = str(fields.get("currency") or "").strip().upper()
    for key in ("daily_budget", "call_allowance"):
        value = fields.get(key)
        if value in (None, ""):
            p[key] = None
            continue
        try:
            n = Decimal(str(value))
            if not n.is_finite() or n <= 0 or n > Decimal("1000000000") or n.as_tuple().exponent < -6:
                raise ValueError()
            p[key] = str(n)
        except (InvalidOperation, ValueError, TypeError):
            raise LimitError(f"{key}: importe positivo, hasta seis decimales.") from None
    money = p["daily_budget"] is not None or p["call_allowance"] is not None or bool(p["currency"])
    if money and (not re.fullmatch(r"[A-Z]{3}", p["currency"]) or p["daily_budget"] is None or p["call_allowance"] is None):
        raise LimitError("Configura juntos moneda, presupuesto diario y reserva declarada por llamada.")
    if money and Decimal(p["call_allowance"]) > Decimal(p["daily_budget"]):
        raise LimitError("La reserva por llamada supera el presupuesto diario.")
    return p


def local_metrics(path):
    """Read-only controller-host samples. Missing/non-portable values remain UNKNOWN."""
    values = {"memory_mb": None, "disk_mb": None, "load_per_cpu": None}
    try:
        with open("/proc/meminfo", encoding="ascii") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    values["memory_mb"] = int(line.split()[1]) / 1024
                    break
    except (OSError, ValueError, IndexError):
        pass
    try:
        values["disk_mb"] = shutil.disk_usage(path).free / (1024 * 1024)
    except OSError:
        pass
    try:
        cpus = os.cpu_count()
        if cpus:
            values["load_per_cpu"] = os.getloadavg()[0] / cpus
    except (OSError, AttributeError):
        pass
    return values


class ReviewLimits:
    def __init__(self, store, db, *, clock=time.time, metrics=local_metrics):
        self.store, self.db, self.clock, self.metrics = store, db, clock, metrics
        self.conn().executescript("""
            CREATE TABLE IF NOT EXISTS review_policies (
              project_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS review_admissions (
              review_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, day TEXT NOT NULL,
              policy_revision INTEGER NOT NULL, currency TEXT NOT NULL, allowance TEXT,
              active INTEGER NOT NULL, outcome TEXT NOT NULL, created_at REAL NOT NULL,
              cooldown_s INTEGER);
            CREATE INDEX IF NOT EXISTS review_admissions_project ON review_admissions(project_id, day);
            CREATE TABLE IF NOT EXISTS review_plan_usage (
              review_id TEXT PRIMARY KEY REFERENCES review_admissions(review_id), data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS review_cooldowns (
              project_id TEXT PRIMARY KEY, until REAL NOT NULL);
        """)
        # Import legacy calls without manufacturing a price or an outcome. No execution-store writes.
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            for r in c.execute("SELECT * FROM reviews WHERE simulated=0 AND id NOT IN (SELECT review_id FROM review_admissions)").fetchall():
                job = db.job(r["job_id"])
                if job is None:
                    continue
                uncertain = r["state"] not in ("finished", "stale")
                c.execute("INSERT INTO review_admissions VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                          (r["id"], job["project_id"], self.day(r["created_at"]), 0, "", None,
                           int(uncertain), "legacy_unknown" if uncertain else "response_received", r["created_at"]))
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise

    def conn(self):
        return self.store.conn()

    @staticmethod
    def day(now):
        return datetime.fromtimestamp(now, timezone.utc).date().isoformat()

    def policy(self, project):
        r = self.conn().execute("SELECT * FROM review_policies WHERE project_id=?", (project,)).fetchone()
        try:
            p = parse_policy(json.loads(r["data"])) if r else parse_policy({})
        except (ValueError, TypeError):
            raise LimitError("Política conservada ilegible; no se admite otra llamada.") from None
        return {**p, "revision": r["revision"] if r else 0}

    def save(self, project, fields, expected):
        p = parse_policy(fields)
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            old = self.policy(project)
            if str(old["revision"]) != str(expected):
                raise LimitError("Los límites cambiaron. Recarga antes de guardar.")
            # Changing currency must not turn today's other-currency allowances into free calls.
            if p["currency"] and c.execute("SELECT 1 FROM review_admissions WHERE project_id=? AND day=? AND currency!='' AND currency!=?", (project, self.day(self.clock()), p["currency"])).fetchone():
                raise LimitError("Ya hay reservas de hoy en otra moneda; no se convierten ni se borran.")
            c.execute("INSERT INTO review_policies VALUES (?,?,?) ON CONFLICT(project_id) DO UPDATE SET revision=excluded.revision,data=excluded.data",
                      (project, old["revision"] + 1, json.dumps(p, sort_keys=True, allow_nan=False)))
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise

    def status(self, project):
        p = self.policy(project)
        now = self.clock()
        rows = self.conn().execute("SELECT * FROM review_admissions WHERE project_id=? AND day=?", (project, self.day(now))).fetchall()
        active = self.conn().execute("SELECT count(*) FROM review_admissions WHERE project_id=? AND active=1", (project,)).fetchone()[0]
        cooldown = self.conn().execute("SELECT until FROM review_cooldowns WHERE project_id=?", (project,)).fetchone()
        unknown = sum(r["allowance"] is None or r["currency"] != p["currency"] for r in rows)
        try:
            amounts = [Decimal(r["allowance"]) for r in rows if r["allowance"] is not None and r["currency"] == p["currency"]]
            if any(not n.is_finite() or n <= 0 for n in amounts):
                raise ValueError()
            reserved = sum(amounts, Decimal(0))
        except (InvalidOperation, ValueError, TypeError):
            raise LimitError("Libro de reservas ilegible; no se admite otra llamada ni se borra el original.") from None
        return {"policy": p, "observed_at": now, "day": self.day(now), "calls_today": len(rows), "active": active,
                "reserved": str(reserved), "unpriced_calls": unknown,
                "cooldown_until": cooldown[0] if cooldown and cooldown[0] > now else None,
                "metrics": self.metrics(self.store.path.parent), "billing": "UNKNOWN",
                "provider_quota": "UNKNOWN", "external_resources": "UNKNOWN"}

    def claim(self, project, rid, insert_review, *, expected=None):
        """One SQLite transaction covers policy, limits, intent and admission allowance."""
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            if c.execute("SELECT 1 FROM reviews WHERE id=?", (rid,)).fetchone():
                c.execute("COMMIT")
                return None
            view = self.status(project)
            p = view["policy"]
            if expected is not None and str(p["revision"]) != str(expected):
                raise LimitError("Los límites cambiaron; prepara otra vista previa.")
            if view["cooldown_until"]:
                raise LimitError("Espera configurada tras 429 vigente; no se ha enviado ni reintentado.")
            if p["max_concurrent"] is not None and view["active"] >= p["max_concurrent"]:
                raise LimitError("Límite de revisiones concurrentes; incluye efectos inciertos conservados.")
            if p["max_calls_day"] is not None and view["calls_today"] >= p["max_calls_day"]:
                raise LimitError("Límite diario de llamadas alcanzado; no se amplía automáticamente.")
            if p["daily_budget"] is not None:
                if view["unpriced_calls"]:
                    raise LimitError("Hay llamadas de hoy sin reserva monetaria conocida; presupuesto no verificable.")
                if Decimal(view["reserved"]) + Decimal(p["call_allowance"]) > Decimal(p["daily_budget"]):
                    raise LimitError("Presupuesto diario de admisión agotado; reservas conservadas.")
            for key, metric, exceeds in (("min_memory_mb", "memory_mb", False), ("min_disk_mb", "disk_mb", False), ("max_load_per_cpu", "load_per_cpu", True)):
                if p[key] is not None:
                    value = view["metrics"][metric]
                    if value is None or not math.isfinite(value) or (value > p[key] if exceeds else value < p[key]):
                        raise LimitError(f"Admisión bloqueada por {key}: umbral local no satisfecho o UNKNOWN.")
            insert_review(c)
            now = view["observed_at"]
            c.execute("INSERT INTO review_admissions VALUES (?,?,?,?,?,?,1,'in_flight',?,?)",
                      (rid, project, self.day(now), p["revision"], p["currency"], p["call_allowance"], now, p["cooldown_429_s"]))
            c.execute("COMMIT")
            return {"project_id": project, "policy_revision": p["revision"], "day": self.day(now),
                    "currency": p["currency"] or None, "declared_allowance": p["call_allowance"],
                    "billing": "UNKNOWN", "provider_quota": "UNKNOWN"}
        except BaseException:
            c.execute("ROLLBACK")
            raise

    def plan_usage(self, goal_id):
        # Only the initial external draft is admitted; subsequent recovery is local.
        row = self.conn().execute("SELECT data FROM review_plan_usage WHERE review_id=?",
                                  (f"goal-plan:{goal_id}:1",)).fetchone()
        return json.loads(row[0]) if row else {}

    def finish(self, rid, *, response_received=False, diagnostic=None, usage=None):
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            row = c.execute("SELECT * FROM review_admissions WHERE review_id=?", (rid,)).fetchone()
            if row:
                if usage:
                    c.execute("INSERT OR IGNORE INTO review_plan_usage VALUES (?,?)", (rid,json.dumps(usage)))
                known = response_received or (diagnostic or {}).get("request_outcome") == "response_rejected"
                c.execute("UPDATE review_admissions SET active=?,outcome=? WHERE review_id=?",
                          (0 if known else 1, "response_received" if known else "uncertain", rid))
                if (diagnostic or {}).get("category") == "quota_or_rate_limit":
                    if row["cooldown_s"]:
                        until = self.clock() + row["cooldown_s"]
                        c.execute("INSERT INTO review_cooldowns VALUES (?,?) ON CONFLICT(project_id) DO UPDATE SET until=MAX(until,excluded.until)", (row["project_id"], until))
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
