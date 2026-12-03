"""Application store (SQLite, WAL, synchronous=FULL). Separate from the LangGraph checkpoints.

Data model (stable ids, one queue):
  tasks / task_revisions   what to do (objective, instructions, criteria, destination, priority, dependencies)
  schedules                when to repeat a task (spec in schedule_revisions)
  occurrences              one row per planned instant (UNIQUE schedule_id+scheduled_for)
  jobs                     one execution: intents, attempts, status, result and evidence
Ad-hoc encargos are tasks without a schedule. The dispatcher only ever consumes queued jobs.
"""
from __future__ import annotations

import contextlib
import hashlib
import re
import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from .dependency_ids import valid_dependencies
from .goals import SCHEMA as SCHEMA_V6, PACKAGE_SCHEMA

from .plan_critique import AUDIT_SCHEMA, SCHEMA as PLAN_READING_SCHEMA

EVENT_MESSAGE_LIMIT = 2000
SCHEMA_VERSION = 9

SCHEMA_V5 = """
CREATE TABLE IF NOT EXISTS ticket_preparations (
  task_id TEXT NOT NULL,
  task_revision INTEGER NOT NULL,
  state TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (task_id, task_revision),
  FOREIGN KEY (task_id, task_revision) REFERENCES task_revisions(task_id, revision)
);
"""

SCHEMA_V0 = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  dedup_key TEXT NOT NULL UNIQUE,
  project_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  title TEXT NOT NULL,
  instructions TEXT NOT NULL,
  criteria_json TEXT NOT NULL,
  nonce TEXT NOT NULL,
  status TEXT NOT NULL,
  status_detail TEXT,
  created_by TEXT NOT NULL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  started_at REAL,
  sent_at REAL,
  finished_at REAL,
  agent_status TEXT,
  settled_at REAL,
  blocked_reason TEXT,
  blocked_excerpt TEXT,
  output_text TEXT,
  output_at REAL,
  result_json TEXT,
  decision_json TEXT,
  cancel_requested INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created_at);
CREATE TABLE IF NOT EXISTS intents (
  job_id TEXT NOT NULL REFERENCES jobs(id),
  kind TEXT NOT NULL,
  state TEXT NOT NULL,
  detail_json TEXT NOT NULL DEFAULT '{}',
  updated_at REAL NOT NULL,
  PRIMARY KEY (job_id, kind)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT,
  at REAL NOT NULL,
  kind TEXT NOT NULL,
  message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_job ON events(job_id, id);
CREATE TABLE IF NOT EXISTS reservations (
  resource TEXT PRIMARY KEY,
  job_id TEXT NOT NULL REFERENCES jobs(id),
  at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL REFERENCES jobs(id),
  interrupt_id TEXT NOT NULL,
  choice TEXT NOT NULL,
  decided_by TEXT NOT NULL,
  at REAL NOT NULL,
  applied INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS agent_instances (
  herdr_name TEXT PRIMARY KEY,
  agent_id TEXT NOT NULL,
  project_id TEXT NOT NULL,
  workspace_id TEXT,
  pane_id TEXT,
  terminal_id TEXT,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  origin TEXT NOT NULL,                 -- adhoc | schedule | legacy
  revision INTEGER NOT NULL,
  created_by TEXT NOT NULL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS task_revisions (
  task_id TEXT NOT NULL REFERENCES tasks(id),
  revision INTEGER NOT NULL,
  title TEXT NOT NULL,
  objective TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  target_json TEXT NOT NULL,
  priority INTEGER NOT NULL DEFAULT 0,
  depends_on_json TEXT NOT NULL DEFAULT '[]',
  instructions TEXT NOT NULL,
  criteria_json TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at REAL NOT NULL,
  PRIMARY KEY (task_id, revision)
);
CREATE TABLE IF NOT EXISTS schedules (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL REFERENCES tasks(id),
  create_key TEXT UNIQUE,
  revision INTEGER NOT NULL,
  spec_json TEXT NOT NULL,
  state TEXT NOT NULL,                  -- active | paused | finished
  next_fire_utc REAL,
  last_fire_utc REAL,
  created_by TEXT NOT NULL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS schedules_due ON schedules(state, next_fire_utc);
CREATE TABLE IF NOT EXISTS schedule_revisions (
  schedule_id TEXT NOT NULL REFERENCES schedules(id),
  revision INTEGER NOT NULL,
  spec_json TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at REAL NOT NULL,
  PRIMARY KEY (schedule_id, revision)
);
CREATE TABLE IF NOT EXISTS occurrences (
  id TEXT PRIMARY KEY,
  schedule_id TEXT NOT NULL REFERENCES schedules(id),
  task_id TEXT NOT NULL REFERENCES tasks(id),
  task_revision INTEGER NOT NULL,
  schedule_revision INTEGER NOT NULL,
  scheduled_for REAL NOT NULL,
  local_label TEXT NOT NULL,
  status TEXT NOT NULL,                 -- queued | skipped | missed | superseded
  reason TEXT,
  coalesced INTEGER NOT NULL DEFAULT 0,
  job_id TEXT REFERENCES jobs(id),
  created_at REAL NOT NULL,
  UNIQUE (schedule_id, scheduled_for)
);
CREATE INDEX IF NOT EXISTS occurrences_sched ON occurrences(schedule_id, scheduled_for);
"""

SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS inbound_sources (
 source_key TEXT PRIMARY KEY, checkpoint TEXT NOT NULL DEFAULT '{}', version INTEGER NOT NULL DEFAULT 0,
 status TEXT NOT NULL DEFAULT 'NOT_READ', error TEXT, refreshed_at REAL, next_refresh_at REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS inbound_events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, source_key TEXT NOT NULL, source_id TEXT NOT NULL,
 project_id TEXT NOT NULL, agent_id TEXT NOT NULL, assignment_id TEXT NOT NULL,
 source_event_id TEXT NOT NULL, revision TEXT NOT NULL, kind TEXT NOT NULL, phase TEXT NOT NULL,
 text TEXT NOT NULL, source_at TEXT, observed_at REAL NOT NULL, origin_json TEXT NOT NULL,
 UNIQUE(source_key, source_event_id, revision));
CREATE INDEX IF NOT EXISTS inbound_scope ON inbound_events(project_id, agent_id, assignment_id, id);
"""

SCHEMA_V3 = """
CREATE TABLE IF NOT EXISTS managed_bridges (
 project_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
 poll_seconds INTEGER NOT NULL DEFAULT 60, revision INTEGER NOT NULL DEFAULT 1,
 status TEXT NOT NULL, last_attempt REAL, last_contact REAL, last_error TEXT,
 cursor TEXT, last_event_json TEXT, next_check REAL NOT NULL DEFAULT 0,
 failures INTEGER NOT NULL DEFAULT 0);
"""

SCHEMA_V4 = """
CREATE TABLE IF NOT EXISTS local_acceptance_decisions (
  sequence INTEGER PRIMARY KEY AUTOINCREMENT,
  decision_id TEXT NOT NULL UNIQUE,
  job_id TEXT NOT NULL REFERENCES jobs(id),
  evidence_sha256 TEXT NOT NULL,
  choice TEXT NOT NULL CHECK(choice IN ('accepted','rejected','revoked')),
  checked_criteria_json TEXT NOT NULL,
  note TEXT NOT NULL,
  decided_by TEXT NOT NULL,
  decided_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS local_acceptance_job ON local_acceptance_decisions(job_id, sequence);
"""

V1_JOB_COLUMNS = {
    "task_id": "TEXT", "task_revision": "INTEGER", "occurrence_id": "TEXT",
    "priority": "INTEGER NOT NULL DEFAULT 0", "target_json": "TEXT", "attempts": "INTEGER NOT NULL DEFAULT 0",
}

TERMINAL = ("succeeded", "failed", "cancelled", "control_published", "control_uncertain", "control_blocked")
# Statuses in which the graph owns the job and the agent/project stay reserved.
ACTIVE = ("reserved", "preparing", "waiting_agent", "blocked", "sending", "running",
          "uncertain", "needs_decision", "resuming", "error")
PRE_SEND = ("queued", "reserved", "preparing", "waiting_agent")


def unsent_intent(send_state: str | None, sent_at, attempts, rejected_attempts) -> bool:
    """Recorded pre-send condition; absence or conflicting evidence is not permission."""
    return (send_state == "planned" and sent_at is None
            and type(attempts) is int and type(rejected_attempts) is int
            and 0 <= attempts == rejected_attempts)


def cancellation_action(status: str, send_state: str | None, sent_at, attempts, rejected_attempts) -> str | None:
    """One conservative rule for UI hints and the transactional cancel operation.

    A queued label alone is not proof of no send. Missing/uncertain intent or a
    retained send timestamp must be reconciled without rewriting that evidence.
    """
    if not unsent_intent(send_state, sent_at, attempts, rejected_attempts):
        return None
    if status in ("queued", "control_blocked"):
        return "cancelled"
    if status in ACTIVE and status != "needs_decision":
        return "requested"
    return None


def now() -> float:
    return time.time()


def new_id(prefix: str) -> str:
    return prefix + secrets.token_hex(5)


class DB:
    def __init__(self, path: Path, backup_dir: Path | None = None, *, max_reserved_jobs: int | None = None):
        if max_reserved_jobs is not None and (type(max_reserved_jobs) is not int or max_reserved_jobs < 1):
            raise ValueError('max_reserved_jobs debe ser un entero positivo o None')
        self.path = path
        self.max_reserved_jobs = max_reserved_jobs
        self.remote_ready = None  # optional local gate supplied by the remote manager, never network I/O
        self.remote_completion_valid = None  # current remote acceptance/evidence, not a historical status string
        self.on_ticket_commit = None  # optional Event.set callback, after the outer commit
        self._local = threading.local()
        self.migrate(backup_dir or path.parent / "backups")

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, isolation_level=None, timeout=30)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=FULL")
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA busy_timeout=30000")
            self._local.conn = c
        return c

    def discard_thread_connection(self) -> None:
        """Drop only this worker's connection after an unrecoverable SQL error."""
        c = getattr(self._local, "conn", None)
        self._local.conn = None
        if c is not None:
            c.close()

    # ---- migrations ----------------------------------------------------
    def migrate(self, backup_dir: Path) -> None:
        c = self.conn()
        version = c.execute("PRAGMA user_version").fetchone()[0]
        if version >= SCHEMA_VERSION:
            return
        has_data = c.execute("SELECT count(*) FROM sqlite_master WHERE name='jobs'").fetchone()[0]
        if has_data:
            # Consistent copy of the pre-migration store; never overwritten.
            backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            dst = sqlite3.connect(backup_dir / f"app-v{version}-{int(now())}.sqlite")
            c.backup(dst)
            dst.close()
        if version in (6, 7, 8):
            with self.tx() as t:
                t.execute(PACKAGE_SCHEMA)
                t.execute(PLAN_READING_SCHEMA)
                t.execute(AUDIT_SCHEMA)
                t.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            return
        c.executescript(SCHEMA_V0)
        with self.tx() as t:
            for stmt in [s for s in SCHEMA_V1.split(";") if s.strip()]:
                t.execute(stmt)
            for stmt in [s for s in (SCHEMA_V2 + SCHEMA_V3 + SCHEMA_V4 + SCHEMA_V5 + SCHEMA_V6 + PACKAGE_SCHEMA + PLAN_READING_SCHEMA + AUDIT_SCHEMA).split(";") if s.strip()]:
                t.execute(stmt)
            rcols = {r[1] for r in t.execute("PRAGMA table_info(task_revisions)")}
            if "acceptance_required" not in rcols:
                t.execute("ALTER TABLE task_revisions ADD COLUMN acceptance_required INTEGER NOT NULL DEFAULT 0 CHECK(acceptance_required IN (0,1))")
            cols = {r[1] for r in t.execute("PRAGMA table_info(jobs)")}
            for col, decl in V1_JOB_COLUMNS.items():
                if col not in cols:
                    t.execute(f"ALTER TABLE jobs ADD COLUMN {col} {decl}")
            ecols = {r[1] for r in t.execute("PRAGMA table_info(events)")}
            if "schedule_id" not in ecols:
                t.execute("ALTER TABLE events ADD COLUMN schedule_id TEXT")
            t.execute("CREATE INDEX IF NOT EXISTS events_sched ON events(schedule_id, id)")
            # Legacy executions become revision 1 of their own task; their rows are not rewritten otherwise.
            for j in t.execute("SELECT * FROM jobs WHERE task_id IS NULL").fetchall():
                tid = "t" + j["id"][1:]
                t.execute("INSERT OR IGNORE INTO tasks(id, project_id, origin, revision, created_by, created_at,"
                          " updated_at) VALUES (?,?,?,?,?,?,?)",
                          (tid, j["project_id"], "legacy", 1, j["created_by"], j["created_at"], j["created_at"]))
                t.execute("INSERT OR IGNORE INTO task_revisions(task_id, revision, title, objective, agent_id,"
                          " target_json, priority, depends_on_json, instructions, criteria_json, created_by,"
                          " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                          (tid, 1, j["title"], j["title"], j["agent_id"], json.dumps({"mode": "managed"}), 0, "[]",
                           j["instructions"], j["criteria_json"], j["created_by"], j["created_at"]))
                t.execute("UPDATE jobs SET task_id=?, task_revision=1, target_json=? WHERE id=?",
                          (tid, json.dumps({"mode": "managed"}), j["id"]))
            t.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self.event(None, "migration", f"Esquema migrado de v{version} a v{SCHEMA_VERSION}", t)

    @contextlib.contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        c = self.conn()
        if c.in_transaction:  # nested use joins the caller's transaction
            yield c
            return
        c.execute("BEGIN IMMEDIATE")
        self._local.ticket_changed = False
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        c.execute("COMMIT")
        if self._local.ticket_changed and self.on_ticket_commit is not None:
            self.on_ticket_commit()

    def rows(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        return self.conn().execute(sql, args).fetchall()

    def one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        return self.conn().execute(sql, args).fetchone()

    # ---- events -------------------------------------------------------
    def event(self, job_id: str | None, kind: str, message: str, c: sqlite3.Connection | None = None,
              schedule_id: str | None = None) -> None:
        (c or self.conn()).execute(
            "INSERT INTO events(job_id, schedule_id, at, kind, message) VALUES (?,?,?,?,?)",
            (job_id, schedule_id, now(), kind, message[:EVENT_MESSAGE_LIMIT]))

    def events(self, job_id: str) -> list[sqlite3.Row]:
        return self.rows("SELECT * FROM events WHERE job_id=? ORDER BY id", (job_id,))

    # ---- tasks ----------------------------------------------------------
    def create_task(self, c: sqlite3.Connection, *, project_id: str, origin: str, created_by: str,
                    rev: dict) -> str:
        tid = new_id("t")
        t = now()
        c.execute("INSERT INTO tasks(id, project_id, origin, revision, created_by, created_at, updated_at)"
                  " VALUES (?,?,?,?,?,?,?)", (tid, project_id, origin, 1, created_by, t, t))
        self._insert_revision(c, tid, 1, rev, created_by)
        return tid

    def revise_task(self, c: sqlite3.Connection, task_id: str, rev: dict, by: str) -> int:
        cur = c.execute("SELECT revision FROM tasks WHERE id=?", (task_id,)).fetchone()["revision"]
        n = cur + 1
        self._insert_revision(c, task_id, n, rev, by)
        c.execute("UPDATE tasks SET revision=?, updated_at=? WHERE id=?", (n, now(), task_id))
        self._local.ticket_changed = True
        return n

    def _insert_revision(self, c, task_id: str, n: int, rev: dict, by: str) -> None:
        required = rev.get("acceptance_required", False)
        if type(required) is not bool:
            raise ValueError("La aceptación local requiere una elección explícita sí/no")
        target = rev.get("target") or {"mode": "managed"}
        if required and target.get("mode") not in ("managed", "pinned"):
            raise ValueError("La aceptación local sólo corresponde a encargos Herdr locales")
        c.execute("INSERT INTO task_revisions(task_id, revision, title, objective, agent_id, target_json, priority,"
                  " depends_on_json, instructions, criteria_json, created_by, created_at, acceptance_required)"
                  " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (task_id, n, rev["title"], rev.get("objective") or rev["title"], rev["agent_id"],
                   json.dumps(target), int(rev.get("priority", 0)),
                   json.dumps(rev.get("depends_on", [])), rev["instructions"], json.dumps(rev["criteria"]), by, now(), int(required)))

    def task(self, task_id: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM tasks WHERE id=?", (task_id,))

    def task_revision(self, task_id: str, revision: int | None = None, c=None) -> sqlite3.Row | None:
        c = c or self.conn()
        if revision is None:
            revision = c.execute("SELECT revision FROM tasks WHERE id=?", (task_id,)).fetchone()["revision"]
        return c.execute("SELECT * FROM task_revisions WHERE task_id=? AND revision=?", (task_id, revision)).fetchone()

    def task_choices(self) -> list[sqlite3.Row]:
        # This is the complete dependency catalogue, not a recent-activity feed.
        # Age must not remove a saved dependency from an edit or make its ID invalid.
        # Include informational status here, without a variable-sized IN query.
        # Rank the jobs once, rather than scanning their full history per task.
        return self.rows("WITH latest AS (SELECT task_id, status, ROW_NUMBER() OVER ("
                         "PARTITION BY task_id ORDER BY created_at DESC, rowid DESC) AS position FROM jobs)"
                         " SELECT t.id, r.title, t.origin, latest.status AS last_status FROM tasks t"
                         " JOIN task_revisions r ON r.task_id=t.id AND r.revision=t.revision"
                         " LEFT JOIN latest ON latest.task_id=t.id AND latest.position=1"
                         " ORDER BY t.created_at DESC, t.rowid DESC")

    def known_task_ids(self) -> set[str]:
        # Validation needs identity, not the informational job history of the picker.
        return {row['id'] for row in self.rows("SELECT t.id FROM tasks t JOIN task_revisions r"
                                              " ON r.task_id=t.id AND r.revision=t.revision")}

    # ---- jobs ---------------------------------------------------------
    def create_job(self, *, dedup_key: str, project_id: str, agent_id: str, title: str,
                   instructions: str, criteria: list[str], created_by: str, task_id: str | None = None,
                   task_revision: int | None = None, occurrence_id: str | None = None, priority: int = 0,
                   target: dict | None = None, c: sqlite3.Connection | None = None,
                   acceptance_required: bool = False) -> tuple[str, bool]:
        """Persist request + dedup key + planned intents atomically, before any external effect."""
        job_id = new_id("j")
        t = now()
        target = target or {"mode": "managed"}
        try:
            with (contextlib.nullcontext(c) if c is not None else self.tx()) as c:
                if task_id is None:
                    task_id = self.create_task(c, project_id=project_id, origin="adhoc", created_by=created_by, rev={
                        "title": title, "agent_id": agent_id, "target": target, "priority": priority,
                        "instructions": instructions, "criteria": criteria, "acceptance_required": acceptance_required})
                    task_revision = 1
                c.execute(
                    "INSERT INTO jobs(id, dedup_key, project_id, agent_id, title, instructions, criteria_json,"
                    " nonce, status, created_by, created_at, updated_at, task_id, task_revision, occurrence_id,"
                    " priority, target_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (job_id, dedup_key, project_id, agent_id, title, instructions, json.dumps(criteria),
                     secrets.token_hex(8), "queued", created_by, t, t, task_id, task_revision, occurrence_id,
                     priority, json.dumps(target)))
                for kind in ("ensure_agent", "send_prompt"):
                    c.execute("INSERT INTO intents(job_id, kind, state, updated_at) VALUES (?,?,?,?)",
                              (job_id, kind, "planned", t))
                self.event(job_id, "submitted", f"Encargo recibido de {created_by}", c)
                self._local.ticket_changed = True
            return job_id, True
        except sqlite3.IntegrityError:
            if c is not None and c.in_transaction and occurrence_id:
                raise
            row = self.one("SELECT id FROM jobs WHERE dedup_key=?", (dedup_key,))
            if row is None:
                raise
            self.event(row["id"], "duplicate", "Envío repetido con la misma clave; no se crea otro encargo")
            return row["id"], False

    def job(self, job_id: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM jobs WHERE id=?", (job_id,))

    def jobs(self, statuses: tuple[str, ...] | None = None, limit: int = 200) -> list[sqlite3.Row]:
        if statuses:
            q = ",".join("?" * len(statuses))
            return self.rows(f"SELECT * FROM jobs WHERE status IN ({q}) ORDER BY created_at DESC LIMIT ?",
                             (*statuses, limit))
        return self.rows("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,))

    def update_job(self, job_id: str, c: sqlite3.Connection | None = None, **fields: Any) -> None:
        fields["updated_at"] = now()
        cols = ", ".join(f"{k}=?" for k in fields)
        (c or self.conn()).execute(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), job_id))

    # ---- intents ------------------------------------------------------
    def intent(self, job_id: str, kind: str) -> dict:
        r = self.one("SELECT * FROM intents WHERE job_id=? AND kind=?", (job_id, kind))
        return {"state": r["state"], "detail": json.loads(r["detail_json"]), "updated_at": r["updated_at"]}

    def set_intent(self, job_id: str, kind: str, state: str, detail: dict | None = None,
                   c: sqlite3.Connection | None = None) -> None:
        (c or self.conn()).execute(
            "UPDATE intents SET state=?, detail_json=?, updated_at=? WHERE job_id=? AND kind=?",
            (state, json.dumps(detail or {}), now(), job_id, kind))

    def intents(self, job_id: str) -> list[sqlite3.Row]:
        return self.rows("SELECT * FROM intents WHERE job_id=? ORDER BY kind", (job_id,))

    # ---- queue / reservations ----------------------------------------
    def paused(self) -> bool:
        r = self.one("SELECT value FROM settings WHERE key='queue_paused'")
        return bool(r and r["value"] == "1")

    def set_paused(self, paused: bool, by: str) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO settings(key, value) VALUES ('queue_paused', ?)"
                      " ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("1" if paused else "0",))
            self.event(None, "queue", f"Cola {'pausada' if paused else 'reanudada'} por {by}", c)

    @staticmethod
    def remote_target(job) -> dict | None:
        """Pinned remote identity, not inferred from a local agent or path."""
        target = json.loads(job['target_json'] or '{}') if 'target_json' in job.keys() else {}
        if not isinstance(target, dict):
            raise ValueError('Destino retenido no interpretable')
        if target.get('mode') != 'remote_machine':
            return None
        for key in ('machine_id', 'project_id', 'agent_id', 'thread_id'):
            value = target.get(key)
            if not isinstance(value, str) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}', value) is None:
                raise ValueError('Destino remoto incompleto o inválido')
        if target['project_id'] != job['project_id'] or target['agent_id'] != job['agent_id']:
            raise ValueError('Destino remoto pertenece a otro proyecto o agente')
        deps = target.get('remote_dependencies', [])
        if not valid_dependencies(deps):
            raise ValueError('Dependencias remotas inválidas')
        return target

    def reservation_resources(self, job):
        base = self.resources(job)
        lane = getattr(self, 'lane_resources', lambda _: None)(job)
        if lane:
            return tuple(r for r in base if r != f"project:{job['project_id']}") + lane
        return base

    @staticmethod
    def resources(job) -> tuple[str, ...]:
        target = json.loads(job['target_json'] or '{}') if 'target_json' in job.keys() else {}
        if target.get('mode') == 'remote_machine':
            # Length-prefixed/canonical identity hashing avoids delimiter aliases.
            # Keep the global project reservation, including local/remote overlap.
            def key(*parts):
                return hashlib.sha256(json.dumps(parts, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()
            return ("remote-agent:" + key(target.get('machine_id'), job['agent_id']),
                    f"project:{job['project_id']}",
                    "remote-thread:" + key(target.get('machine_id'), target.get('thread_id')))
        if target.get('mode') == 'goal_acp':
            return (f"project:{job['project_id']}", f"goal-acp:{target['machine']}")
        if target.get('mode') == 'control':
            return (f"control:{job['project_id']}", f"project:{job['project_id']}",
                    f"control-channel:{target.get('channel_sha256', 'unconfigured')}")
        # One conversation per agent per project: the herdr name identifies that conversation's terminal.
        return (f"agent:{job['agent_id']}", f"project:{job['project_id']}",
                f"conversation:orq-{job['agent_id']}-{job['project_id']}")

    def dependency_succeeded(self, job) -> bool:
        """Legacy local dependencies keep their rule; opted-in jobs require current acceptance.

        This callback reads retained evidence only. A previously accepted remote
        receipt may have been superseded without rewriting historical job status.
        """
        if job is None or job['status'] != 'succeeded':
            return False
        try:
            remote = self.remote_target(job)
        except (ValueError, TypeError):
            return False
        if remote is None:
            from .local_acceptance import dependency_valid
            return dependency_valid(self, job)
        if not callable(self.remote_completion_valid):
            return False
        try:
            return self.remote_completion_valid(job) is True
        except Exception:
            return False

    def _deps_pending(self, c, job) -> list[str]:
        if not job["task_id"]:
            return []
        rev = c.execute("SELECT depends_on_json FROM task_revisions WHERE task_id=? AND revision=?",
                        (job["task_id"], job["task_revision"])).fetchone()
        if rev is None:
            raise ValueError('No se conserva la revisión de dependencias')
        dependencies = json.loads(rev["depends_on_json"])
        if not isinstance(dependencies, list) or not all(isinstance(dep, str) and dep for dep in dependencies):
            raise ValueError('Dependencias retenidas no interpretables')
        pending = []
        for dep in dependencies:
            last = c.execute("SELECT * FROM jobs WHERE task_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                             (dep,)).fetchone()
            if not self.dependency_succeeded(last):
                pending.append(dep)
        return pending

    def defer_unaccepted_dependencies(self, job_id: str, c=None) -> bool:
        """Return an untouched job to the same queue if its opted-in prerequisite changed.

        The send intent is the durable effect boundary. Already attempted work is
        never cancelled/repeated by a later revocation. Same transaction as claim.
        """
        from .local_acceptance import pending_required_dependencies
        with (contextlib.nullcontext(c) if c is not None else self.tx()) as c:
            job = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            send = c.execute("SELECT state FROM intents WHERE job_id=? AND kind='send_prompt'", (job_id,)).fetchone()
            if job is None or send is None or send['state'] != 'planned' or job['status'] in TERMINAL:
                return False
            pending = pending_required_dependencies(self, job, c)
            if not pending:
                return False
            detail = "Esperando aceptación vigente de dependencias: " + ', '.join(pending)
            self.update_job(job_id, c, status='queued', status_detail=detail)
            self.release(job_id, c)
            if job['status_detail'] != detail:
                self.event(job_id, 'waiting_acceptance', detail, c)
            return True

    def _queue_data_error(self, c, job, message: str) -> None:
        # A diagnostic only: never repair the retained bytes, infer empty
        # dependencies, change execution state or release an uncertain owner.
        if job['status_detail'] != message:
            self.update_job(job['id'], c, status_detail=message)
            self.event(job['id'], 'admission_error', message, c)

    def reserve_next(self, exclude_job_ids=()) -> str | None:
        """Atomically reserve agent + project + conversation for the best eligible queued job
        (priority, then age). Jobs with unmet dependencies stay queued."""
        with self.tx() as c:
            r = c.execute("SELECT value FROM settings WHERE key='queue_paused'").fetchone()
            if r and r["value"] == "1":
                return None
            # A durable job may own several resources. Count it once, including
            # uncertain/parked owners; never free them merely to admit new work.
            # The same BEGIN IMMEDIATE covers this check and all new reservations.
            if self.max_reserved_jobs is not None:
                occupied = c.execute('SELECT COUNT(DISTINCT job_id) FROM reservations').fetchone()[0]
                if occupied >= self.max_reserved_jobs:
                    return None
            held = {x["resource"] for x in c.execute("SELECT resource FROM reservations")}
            for j in c.execute("SELECT * FROM jobs WHERE status='queued'"
                               " ORDER BY priority DESC, created_at, rowid").fetchall():
                if j['id'] in exclude_job_ids:
                    continue
                if c.execute("SELECT 1 FROM jobs WHERE project_id=? AND status IN ('control_uncertain','control_blocked')", (j['project_id'],)).fetchone():
                    self.update_job(j['id'], c, status_detail='Publicación CONTROL pendiente de conciliación; no se repite')
                    continue
                try:
                    remote = self.remote_target(j)
                except (ValueError, TypeError):
                    self._queue_data_error(c, j, 'Destino retenido inválido; revisa su identidad antes de reservar')
                    continue
                if remote is not None:
                    ready, detail = False, 'Gestor remoto no disponible; no se reserva ni se usa Herdr local'
                    if callable(self.remote_ready):
                        try:
                            checked = self.remote_ready(j)
                            if isinstance(checked, tuple) and len(checked) == 2 and type(checked[0]) is bool and isinstance(checked[1], str):
                                ready, detail = checked
                        except Exception:
                            detail = 'No se pudo verificar el destino o sus dependencias remotas; no se despacha'
                    if not ready:
                        detail = detail[:500] or 'Destino remoto no preparado; no se despacha'
                        if j['status_detail'] != detail:
                            self.update_job(j['id'], c, status_detail=detail)
                            self.event(j['id'], 'waiting_remote', detail, c)
                        continue
                # Unknown legacy owners remain exclusive in both directions. Only
                # pairs of independently revalidated configured lanes may overlap.
                lane_fn=getattr(self,'lane_for_job',None)
                peers=c.execute("""SELECT DISTINCT j2.* FROM jobs j2 JOIN reservations r ON r.job_id=j2.id
                                  WHERE j2.project_id=? ORDER BY j2.created_at,j2.id""",(j['project_id'],)).fetchall()
                if peers and (f"project:{j['project_id']}" in held or
                              not (lane_fn and all(lane_fn(j,p) for p in peers))):
                    owners = ', '.join(peer['id'] for peer in peers[:3])
                    detail = f'En cola por las reservas de {owners}.'
                    if any(peer['status'] == 'uncertain' for peer in peers):
                        detail += ' Hay un envío anterior pendiente de conciliación.'
                    if j['status_detail'] != detail:
                        self.update_job(j['id'],c,status_detail=detail)
                    continue
                res = self.reservation_resources(j)
                if any(x in held for x in res):
                    continue
                try:
                    deps = self._deps_pending(c, j)
                except (ValueError, TypeError):
                    self._queue_data_error(c, j, 'Dependencias no interpretables o revisión ausente; conserva el registro y concilia antes de reservar')
                    continue
                if deps:
                    detail = f"Esperando dependencias: {', '.join(deps)}"
                    if j["status_detail"] != detail:
                        self.update_job(j["id"], c, status_detail=detail)
                        self.event(j["id"], "waiting_dependencies", detail, c)
                    continue
                t = now()
                for x in res:
                    c.execute("INSERT INTO reservations(resource, job_id, at) VALUES (?,?,?)", (x, j["id"], t))
                self.update_job(j["id"], c, status="reserved", started_at=t, status_detail=None)
                self.event(j["id"], "reserved", f"Reservados {', '.join(res)}", c)
                return j["id"]
        return None

    def release(self, job_id: str, c: sqlite3.Connection | None = None) -> None:
        (c or self.conn()).execute("DELETE FROM reservations WHERE job_id=?", (job_id,))

    def reservations(self) -> list[sqlite3.Row]:
        return self.rows("SELECT * FROM reservations ORDER BY resource")

    def rejected_attempts(self, job_id: str, c: sqlite3.Connection | None = None) -> int:
        # Each transport rejection is written once, in the same transaction that
        # resets its attempted send to planned. A resend authorization alone is
        # not evidence that any previous attempt was rejected without writing.
        return (c or self.conn()).execute(
            "SELECT COUNT(*) FROM events WHERE job_id=? AND kind='send_rejected'", (job_id,)).fetchone()[0]

    def cancel(self, job_id: str, by: str, reason: str | None = None, c: sqlite3.Connection | None = None) -> str:
        with (contextlib.nullcontext(c) if c is not None else self.tx()) as c:
            j = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if j is None:
                return "not_found"
            send = c.execute("SELECT state FROM intents WHERE job_id=? AND kind='send_prompt'", (job_id,)).fetchone()
            action = cancellation_action(j["status"], send["state"] if send else None, j["sent_at"], j["attempts"], self.rejected_attempts(job_id, c))
            why = reason or f"Cancelado por {by}"
            if action == "cancelled":
                self.update_job(job_id, c, status="cancelled", finished_at=now(), status_detail=why)
                self.event(job_id, "cancelled", f"{why} (en cola, no enviado)", c)
                return "cancelled"
            if action == "requested":
                self.update_job(job_id, c, cancel_requested=1)
                self.event(job_id, "cancel_requested", f"{why} (aún no enviado)", c)
                return "requested"
            return "not_cancellable"

    # ---- decisions (answers to LangGraph interrupts) ------------------
    def record_decision(self, *, decision_id: str, job_id: str, interrupt_id: str, choice: str, by: str) -> str:
        try:
            with self.tx() as c:
                j = c.execute("SELECT status, decision_json, sent_at, attempts FROM jobs WHERE id=?", (job_id,)).fetchone()
                if j is None or j["status"] != "needs_decision" or not j["decision_json"]:
                    return "not_waiting"
                pending = json.loads(j["decision_json"])
                if pending.get("interrupt_id") != interrupt_id:
                    return "stale"
                if choice not in pending.get("choices", []):
                    return "invalid"
                if choice == "cancel":
                    send = c.execute("SELECT state FROM intents WHERE job_id=? AND kind='send_prompt'", (job_id,)).fetchone()
                    if pending.get("kind") != "target_changed" or not unsent_intent(send["state"] if send else None, j["sent_at"], j["attempts"], self.rejected_attempts(job_id, c)):
                        return "invalid"
                c.execute("INSERT INTO decisions(id, job_id, interrupt_id, choice, decided_by, at)"
                          " VALUES (?,?,?,?,?,?)", (decision_id, job_id, interrupt_id, choice, by, now()))
                self.update_job(job_id, c, status="resuming", status_detail=f"Decisión: {choice}")
                self.event(job_id, "decision", f"{by} eligió '{choice}'", c)
                return "ok"
        except sqlite3.IntegrityError:
            return "duplicate"

    def pending_decision(self, job_id: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM decisions WHERE job_id=? AND applied=0 ORDER BY at DESC LIMIT 1", (job_id,))

    def mark_decision_applied(self, decision_id: str) -> None:
        self.conn().execute("UPDATE decisions SET applied=1 WHERE id=?", (decision_id,))

    # ---- herdr instances ----------------------------------------------
    def instance(self, herdr_name: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM agent_instances WHERE herdr_name=?", (herdr_name,))

    def save_instance(self, herdr_name: str, agent_id: str, project_id: str, **refs: Any) -> None:
        cur = self.instance(herdr_name)
        vals = {k: (cur[k] if cur else None) for k in ("workspace_id", "pane_id", "terminal_id")}
        vals.update({k: v for k, v in refs.items() if v is not None})
        self.conn().execute(
            "INSERT INTO agent_instances(herdr_name, agent_id, project_id, workspace_id, pane_id, terminal_id,"
            " updated_at) VALUES (?,?,?,?,?,?,?) ON CONFLICT(herdr_name) DO UPDATE SET"
            " workspace_id=excluded.workspace_id, pane_id=excluded.pane_id, terminal_id=excluded.terminal_id,"
            " updated_at=excluded.updated_at",
            (herdr_name, agent_id, project_id, vals["workspace_id"], vals["pane_id"], vals["terminal_id"], now()))
