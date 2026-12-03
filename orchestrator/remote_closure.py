"""Durable remote closure evidence, not a remote executor or CONTROL owner.

The trusted transport supplies receipts for a pinned dispatch. Neither a model
recommendation nor technical success accepts the delivery. CONTROL observations
mirror the existing owner's check/accept/finish cycle; this store never calls it.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time


class ClosureError(ValueError):
    """Safe, user-facing validation failure."""


class ClosureConflict(ClosureError):
    """A stale form, conflicting replay, or changed identity."""


IDENTITY_FIELDS = {"machine_id", "project_id", "agent_id", "thread_id", "task_id", "dispatch_id"}
TECHNICAL_STATES = {"queued", "running", "blocked", "succeeded", "failed", "unknown"}
CONTROL_STATES = {"OBSERVED", "ACCEPTED_PENDING", "FINISHED"}
CLOSURE_EVIDENCE_KINDS = {"result", "tests", "implementation", "control_receipt"}
EVIDENCE_KINDS = CLOSURE_EVIDENCE_KINDS | {"capture", "diagnostic"}
SCHEMA = "aiorq-remote-receipt/1"
MAX_RECEIPT_BYTES = 262_144


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def require(condition, message):
    if not condition:
        raise ClosureError(message)


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", value) is not None


def sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def valid_text(value, maximum):
    if not isinstance(value, str):
        return False
    try:
        return 0 < len(value.encode("utf-8")) <= maximum and "\x00" not in value
    except UnicodeError:
        return False


def identity_payload(identity):
    require(isinstance(identity, dict) and IDENTITY_FIELDS <= set(identity)
            and not set(identity) - IDENTITY_FIELDS - {"control_sha256"}, "Identidad de encargo incompleta o desconocida")
    require(all(identifier(identity[k]) for k in IDENTITY_FIELDS), "Identidad de encargo no válida")
    if "control_sha256" in identity:
        require(sha(identity["control_sha256"]), "Identidad CONTROL no válida")
    return json.loads(canonical(identity))


def receipt_payload(identity, receipt):
    require(isinstance(receipt, dict) and set(receipt) == {
        "schema", "receipt_id", "sequence", "identity", "technical_status", "summary", "evidence", "control"},
        "Recibo remoto incompatible")
    require(receipt["schema"] == SCHEMA and identifier(receipt["receipt_id"]), "Versión o identificador de recibo no válido")
    require(type(receipt["sequence"]) is int and 1 <= receipt["sequence"] <= 2**63 - 1, "Secuencia de recibo no válida")
    require(identity_payload(receipt["identity"]) == identity, "El recibo pertenece a otro encargo o destino")
    require(isinstance(receipt["technical_status"], str) and receipt["technical_status"] in TECHNICAL_STATES, "Estado técnico de recibo desconocido")
    require(valid_text(receipt["summary"], 32_000) and len(receipt["summary"]) <= 8000, "Resumen de recibo vacío o demasiado largo")
    evidence = receipt["evidence"]
    require(isinstance(evidence, list) and len(evidence) <= 32, "Lista de evidencias no válida")
    seen = set()
    for item in evidence:
        require(isinstance(item, dict) and set(item) == {"id", "kind", "sha256", "content"}, "Evidencia incompatible")
        require(identifier(item["id"]) and item["id"] not in seen, "Identificador de evidencia duplicado o no válido")
        seen.add(item["id"])
        require(isinstance(item["kind"], str) and item["kind"] in EVIDENCE_KINDS, "Tipo de evidencia desconocido")
        require(valid_text(item["content"], 128_000),
                "Evidencia ausente o demasiado grande")
        require(sha(item["sha256"]) and hashlib.sha256(item["content"].encode()).hexdigest() == item["sha256"],
                "El contenido retenido no coincide con su SHA256")
    control = receipt["control"]
    if "control_sha256" not in identity:
        require(control is None, "Un encargo sin CONTROL no puede registrar un cierre CONTROL")
    else:
        require(isinstance(control, dict) and set(control) == {
            "state", "control_sha256", "acceptance_id", "executor_id", "receipt_sha256", "declaration"},
            "Observación CONTROL incompatible")
        require(control["control_sha256"] == identity["control_sha256"] and isinstance(control["state"], str) and control["state"] in CONTROL_STATES,
                "CONTROL no coincide con el encargo")
        if control["state"] == "OBSERVED":
            require(all(control[k] is None for k in ("acceptance_id", "executor_id", "receipt_sha256", "declaration")),
                    "CONTROL observado no puede inventar aceptación o cierre")
        else:
            require(identifier(control["acceptance_id"]) and identifier(control["executor_id"]), "Falta aceptación del propietario CONTROL")
            if control["state"] == "ACCEPTED_PENDING":
                require(control["receipt_sha256"] is None and control["declaration"] is None,
                        "Una aceptación pendiente no es un cierre CONTROL")
            else:
                require(control["declaration"] == "whole-assignment-completed" and sha(control["receipt_sha256"])
                        and control["receipt_sha256"] != identity["control_sha256"], "CONTROL carece de declaración de encargo completo")
                require(any(e["kind"] == "control_receipt" and e["sha256"] == control["receipt_sha256"] for e in evidence),
                        "Falta el recibo CONTROL retenido e íntegro")
    try:
        body = canonical(receipt)
    except (ValueError, TypeError):
        raise ClosureError("Recibo remoto no serializable") from None
    require(len(body.encode()) <= MAX_RECEIPT_BYTES, "Recibo remoto demasiado grande")
    return body


DDL = """
CREATE TABLE IF NOT EXISTS remote_closures (
 dispatch_id TEXT PRIMARY KEY, identity_json TEXT NOT NULL, project_id TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 0, sequence INTEGER NOT NULL DEFAULT 0,
 technical_status TEXT NOT NULL DEFAULT 'unknown', control_state TEXT,
 receipt_id TEXT, receipt_sha256 TEXT, acceptance TEXT NOT NULL DEFAULT 'NOT_REVIEWED',
 accepted_by TEXT, acceptance_note TEXT, accepted_at REAL,
 created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS remote_closure_receipts (
 dispatch_id TEXT NOT NULL REFERENCES remote_closures(dispatch_id), receipt_id TEXT NOT NULL,
 sequence INTEGER NOT NULL, sha256 TEXT NOT NULL, body TEXT NOT NULL, received_at REAL NOT NULL,
 PRIMARY KEY(dispatch_id,receipt_id), UNIQUE(dispatch_id,sequence));
CREATE TABLE IF NOT EXISTS remote_closure_decisions (
 id INTEGER PRIMARY KEY AUTOINCREMENT, dispatch_id TEXT NOT NULL REFERENCES remote_closures(dispatch_id),
 revision INTEGER NOT NULL, receipt_sha256 TEXT NOT NULL, choice TEXT NOT NULL,
 decided_by TEXT NOT NULL, note TEXT NOT NULL, decided_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS remote_closure_advice (
 dispatch_id TEXT NOT NULL REFERENCES remote_closures(dispatch_id), review_id TEXT NOT NULL,
 receipt_sha256 TEXT NOT NULL, recommendation TEXT NOT NULL, created_at REAL NOT NULL,
 PRIMARY KEY(dispatch_id,review_id));
"""


class RemoteClosureStore:
    def __init__(self, path: Path, *, clock=time.time):
        self.path, self.clock = Path(path), clock
        with self._connection() as conn:
            conn.executescript(DDL)

    @contextlib.contextmanager
    def _connection(self):
        conn = sqlite3.connect(self.path, isolation_level=None, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def _tx(self):
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def _row(self, conn, dispatch_id):
        row = conn.execute("SELECT * FROM remote_closures WHERE dispatch_id=?", (dispatch_id,)).fetchone()
        require(row is not None, "Encargo remoto no registrado")
        return row

    def register_dispatch(self, identity):
        identity = identity_payload(identity)
        with self._tx() as conn:
            row = conn.execute("SELECT identity_json FROM remote_closures WHERE dispatch_id=?", (identity["dispatch_id"],)).fetchone()
            if row and row[0] != canonical(identity):
                raise ClosureConflict("La identidad del despacho ya está fijada; no se puede cambiar")
            conn.execute("INSERT OR IGNORE INTO remote_closures(dispatch_id,identity_json,project_id,created_at,updated_at) VALUES (?,?,?,?,?)",
                         (identity["dispatch_id"], canonical(identity), identity["project_id"], self.clock(), self.clock()))
        return self.get(identity["dispatch_id"])

    def record_receipt(self, identity, receipt):
        identity = identity_payload(identity)
        body = receipt_payload(identity, receipt)
        receipt = json.loads(body)
        receipt_hash = hashlib.sha256(body.encode()).hexdigest()
        dispatch_id = identity["dispatch_id"]
        with self._tx() as conn:
            current = self._row(conn, dispatch_id)
            if current["identity_json"] != canonical(identity):
                raise ClosureConflict("Identidad remota cambiada; no se guarda el recibo")
            previous = conn.execute("SELECT sha256 FROM remote_closure_receipts WHERE dispatch_id=? AND receipt_id=?",
                                    (dispatch_id, receipt["receipt_id"])).fetchone()
            if previous:
                if previous[0] != receipt_hash:
                    raise ClosureConflict("El identificador de recibo se repitió con otro contenido")
            else:
                if receipt["sequence"] <= current["sequence"]:
                    raise ClosureConflict("Recibo anterior o secuencia repetida; conserva el estado vigente")
                old = self._receipt(conn, current)
                if old and old["control"] and old["control"]["state"] != "OBSERVED":
                    old_control, new_control = old["control"], receipt["control"]
                    if (new_control["state"] == "OBSERVED" or any(new_control[k] != old_control[k] for k in ("acceptance_id", "executor_id"))
                            or old_control["state"] == "FINISHED" and new_control != old_control):
                        raise ClosureConflict("La aceptación o finalización CONTROL conservada ha cambiado")
                conn.execute("INSERT INTO remote_closure_receipts VALUES (?,?,?,?,?,?)",
                             (dispatch_id, receipt["receipt_id"], receipt["sequence"], receipt_hash, body, self.clock()))
                conn.execute("UPDATE remote_closures SET revision=revision+1,sequence=?,technical_status=?,control_state=?,"
                             "receipt_id=?,receipt_sha256=?,acceptance='NOT_REVIEWED',accepted_by=NULL,acceptance_note=NULL,"
                             "accepted_at=NULL,updated_at=? WHERE dispatch_id=?",
                             (receipt["sequence"], receipt["technical_status"], receipt["control"]["state"] if receipt["control"] else None,
                              receipt["receipt_id"], receipt_hash, self.clock(), dispatch_id))
        return self.get(dispatch_id)

    def _receipt(self, conn, row):
        if row["receipt_id"] is None:
            return None
        saved = conn.execute("SELECT body,sha256 FROM remote_closure_receipts WHERE dispatch_id=? AND receipt_id=?",
                             (row["dispatch_id"], row["receipt_id"])).fetchone()
        require(saved is not None and saved["sha256"] == row["receipt_sha256"]
                and hashlib.sha256(saved["body"].encode()).hexdigest() == row["receipt_sha256"], "El recibo guardado perdió integridad")
        try:
            receipt = json.loads(saved["body"])
            receipt_payload(json.loads(row["identity_json"]), receipt)
        except (ValueError, TypeError, KeyError):
            raise ClosureError("El recibo guardado ya no es verificable") from None
        require(receipt["receipt_id"] == row["receipt_id"] and receipt["sequence"] == row["sequence"]
                and receipt["technical_status"] == row["technical_status"]
                and (receipt["control"]["state"] if receipt["control"] else None) == row["control_state"],
                "Estado y recibo guardados no coinciden")
        return receipt

    @staticmethod
    def _can_accept(receipt):
        return bool(receipt and receipt["technical_status"] == "succeeded"
                    and any(item["kind"] in CLOSURE_EVIDENCE_KINDS for item in receipt["evidence"])
                    and (receipt["control"] is None or receipt["control"]["state"] == "FINISHED"))

    @staticmethod
    def _accepted(conn, row):
        if row["acceptance"] != "ACCEPTED":
            return False
        decision = conn.execute("SELECT * FROM remote_closure_decisions WHERE dispatch_id=? AND revision=?",
                                (row["dispatch_id"], row["revision"] - 1)).fetchone()
        return bool(decision and decision["choice"] == "ACCEPTED"
                    and decision["receipt_sha256"] == row["receipt_sha256"]
                    and decision["decided_by"] == row["accepted_by"] and decision["note"] == row["acceptance_note"])

    def get(self, dispatch_id, *, missing_ok=False):
        with self._connection() as conn:
            conn.execute("BEGIN")
            if missing_ok:
                row = conn.execute("SELECT * FROM remote_closures WHERE dispatch_id=?", (dispatch_id,)).fetchone()
                if row is None:
                    return None  # e.g. CONTROL before its first verified receipt
            else:
                row = self._row(conn, dispatch_id)
            result = dict(row)
            result["identity"] = json.loads(result.pop("identity_json"))
            try:
                receipt = self._receipt(conn, row)
                result.update(receipt=receipt, integrity=True, error=None, can_accept=self._can_accept(receipt))
            except ClosureError as exc:
                result.update(receipt=None, integrity=False, error=str(exc), can_accept=False)
            result["dependency_satisfied"] = bool(result["can_accept"] and self._accepted(conn, row))
            result["advice"] = [dict(x) for x in conn.execute("SELECT review_id,receipt_sha256,recommendation,created_at FROM remote_closure_advice WHERE dispatch_id=? ORDER BY created_at,review_id", (dispatch_id,))]
            for advice in result["advice"]:
                advice["stale"] = advice["receipt_sha256"] != row["receipt_sha256"]
                advice["advisory_only"] = True
            return result

    def accept(self, dispatch_id, revision, by, evidence):
        """Called only by the authenticated operator action, never a receipt/model.

        `evidence` is the operator's explanation of what they checked. Integrity
        proves retained bytes, not truth; this action records their review.
        """
        return self._decide(dispatch_id, revision, by, evidence, "ACCEPTED")

    def reject(self, dispatch_id, revision, by, evidence):
        return self._decide(dispatch_id, revision, by, evidence, "REJECTED")

    def _decide(self, dispatch_id, revision, by, evidence, choice):
        require(type(revision) is int and revision >= 1, "Revisión de cierre no válida")
        require(valid_text(by, 800) and 0 < len(by.strip()) <= 200, "Falta identidad del revisor")
        require(valid_text(evidence, 16_000) and 0 < len(evidence.strip()) <= 4000, "Explica qué evidencia comprobaste")
        with self._tx() as conn:
            row = self._row(conn, dispatch_id)
            # Same request after a lost response is a replay, not another decision.
            prior = conn.execute("SELECT * FROM remote_closure_decisions WHERE dispatch_id=? AND revision=?",
                                 (dispatch_id, revision)).fetchone()
            if prior and row["revision"] == revision + 1 and row["receipt_sha256"] == prior["receipt_sha256"] and prior["choice"] == choice and prior["decided_by"] == by and prior["note"] == evidence:
                return self.get(dispatch_id)
            if row["revision"] != revision:
                raise ClosureConflict("El recibo o su revisión cambiaron; vuelve a revisar la evidencia")
            receipt = self._receipt(conn, row)
            require(receipt is not None, "Todavía no existe recibo que revisar")
            if choice == "ACCEPTED":
                require(self._can_accept(receipt), "Falta éxito técnico, evidencia íntegra o cierre completo CONTROL")
            conn.execute("INSERT INTO remote_closure_decisions(dispatch_id,revision,receipt_sha256,choice,decided_by,note,decided_at) VALUES (?,?,?,?,?,?,?)",
                         (dispatch_id, revision, row["receipt_sha256"], choice, by, evidence, self.clock()))
            conn.execute("UPDATE remote_closures SET revision=revision+1,acceptance=?,accepted_by=?,acceptance_note=?,accepted_at=?,updated_at=? WHERE dispatch_id=?",
                         (choice, by, evidence, self.clock(), self.clock(), dispatch_id))
        return self.get(dispatch_id)

    def record_advice(self, dispatch_id, review_id, receipt_sha256, recommendation):
        require(identifier(review_id) and sha(receipt_sha256), "Identidad de evaluación no válida")
        require(valid_text(recommendation, 32_000) and len(recommendation) <= 8000, "Evaluación vacía o demasiado larga")
        with self._tx() as conn:
            self._row(conn, dispatch_id)
            require(conn.execute("SELECT 1 FROM remote_closure_receipts WHERE dispatch_id=? AND sha256=?", (dispatch_id, receipt_sha256)).fetchone(), "La evaluación no corresponde a un recibo conservado")
            row = conn.execute("SELECT * FROM remote_closure_advice WHERE dispatch_id=? AND review_id=?", (dispatch_id, review_id)).fetchone()
            if row and (row["receipt_sha256"] != receipt_sha256 or row["recommendation"] != recommendation):
                raise ClosureConflict("La evaluación conservada no se puede reescribir")
            conn.execute("INSERT OR IGNORE INTO remote_closure_advice VALUES (?,?,?,?,?)", (dispatch_id, review_id, receipt_sha256, recommendation, self.clock()))
        return self.get(dispatch_id)

    def dependencies_ready(self, dispatch_ids, project_id):
        """Only pinned dispatches in this project, never 'latest succeeded task'."""
        require(isinstance(dispatch_ids, list) and len(dispatch_ids) <= 100 and all(identifier(x) for x in dispatch_ids)
                and len(set(dispatch_ids)) == len(dispatch_ids) and identifier(project_id), "Dependencias remotas no válidas")
        with self._connection() as conn:
            conn.execute("BEGIN")
            for dispatch_id in dispatch_ids:
                row = conn.execute("SELECT * FROM remote_closures WHERE dispatch_id=? AND project_id=?", (dispatch_id, project_id)).fetchone()
                if not row or not self._accepted(conn, row):
                    return False
                try:
                    if not self._can_accept(self._receipt(conn, row)):
                        return False
                except ClosureError:
                    return False
            return True
