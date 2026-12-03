"""One operator allowlist, shared by the web guard and its private settings UI.

Absent state preserves the configured bootstrap list. Saving never edits TOML,
Tailscale, Trading's narrower allowlist, jobs or agent state.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import time


SETTING = "web_access.v1"
AUDIT = "web_access.changed"
KEY = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
# This is a bounded settings form, not a directory import or identity provider.
MAX_FORM_BYTES = 65536
MAX_PREVIEW_AGE = 12 * 3600


class AccessError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def compact(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def parse_logins(text):
    if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_FORM_BYTES:
        raise AccessError("La lista es demasiado grande para este formulario.")
    values = [line.strip() for line in text.splitlines() if line.strip()]
    if not values:
        raise AccessError("Conserva al menos una identidad autorizada.")
    if len(values) != len(set(values)):
        raise AccessError("Hay identidades repetidas. Escribe una sola vez cada identidad.")
    if any(not re.fullmatch(r"[^@\s<>\x00-\x1f\x7f]+@[^@\s<>\x00-\x1f\x7f]+", value) for value in values):
        raise AccessError("Escribe una identidad Tailscale por línea, con formato usuario@dominio y sin espacios.")
    return tuple(sorted(values))


class AccessPolicy:
    def __init__(self, cfg, db, secret, clock=time.time):
        self.db, self.secret, self.clock = db, secret, clock
        self.bootstrap = tuple(sorted(set(cfg.allowed_logins)))
        spec = cfg.trading_sources
        self.required = tuple(sorted(set(spec.allowed_logins))) if spec else ()
        self.base = hashlib.sha256(compact({"bootstrap": self.bootstrap, "trading": self.required}).encode()).hexdigest()

    def _snapshot(self, c):
        row = c.execute("SELECT value FROM settings WHERE key=?", (SETTING,)).fetchone()
        if row is None:
            return {"revision": 0, "logins": self.bootstrap, "source": "config", "last_request": None}
        try:
            value = json.loads(row["value"])
            if (not isinstance(value, dict) or set(value) != {"version", "base", "revision", "logins", "last_request"}
                    or type(value["version"]) is not int or value["version"] != 1 or value["base"] != self.base
                    or type(value["revision"]) is not int or value["revision"] < 1
                    or not isinstance(value["logins"], list)
                    or not all(isinstance(x, str) for x in value["logins"])):
                raise ValueError
            logins = parse_logins("\n".join(value["logins"]))
            if list(logins) != value["logins"] or not set(self.required) <= set(logins):
                raise ValueError
            last = value["last_request"]
            if (not isinstance(last, dict) or set(last) != {"key", "actor", "revision", "digest"}
                    or not isinstance(last["key"], str) or not KEY.fullmatch(last["key"])
                    or not isinstance(last["actor"], str) or last["actor"] not in logins
                    or type(last["revision"]) is not int or last["revision"] != value["revision"] - 1
                    or last["digest"] != hashlib.sha256(compact(logins).encode()).hexdigest()):
                raise ValueError
        except (ValueError, TypeError, KeyError, RecursionError):
            raise AccessError("La política de acceso no se puede verificar. No se ha aplicado una lista alternativa; necesita revisión del operador.", 503) from None
        return {"revision": value["revision"], "logins": logins, "source": "gui", "last_request": last}

    def snapshot(self):
        try:
            c = self.db.conn()
            if c.in_transaction:
                raise AccessError("La política de acceso tiene una transacción sin resolver.", 503)
            return self._snapshot(c)
        except sqlite3.Error:
            raise AccessError("No se puede leer la política de acceso. No se ha aplicado una lista alternativa.", 503) from None

    def _proposal(self, current, actor, text, revision, key):
        if actor not in current["logins"]:
            raise AccessError("La identidad ya no está autorizada para editar el acceso.", 403)
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise AccessError("Solicitud no válida. Vuelve a abrir el editor.")
        if not isinstance(revision, str) or not revision.isascii() or not revision.isdecimal() or len(revision) > 20:
            raise AccessError("Revisión no válida. Vuelve a abrir el editor.")
        expected = int(revision)
        logins = parse_logins(text)
        if actor not in logins:
            raise AccessError("No puedes quitar tu propia identidad desde esta pantalla.")
        if not set(self.required) <= set(logins):
            raise AccessError("La lista debe conservar las identidades autorizadas en Fuentes Trading. Su lista no se cambia aquí.")
        request = {"key": key, "actor": actor, "revision": expected,
                   "digest": hashlib.sha256(compact(logins).encode()).hexdigest()}
        if current["last_request"] == request:
            return {"replay": True, "current": current, "logins": logins, "request": request}
        if expected != current["revision"]:
            raise AccessError("La lista cambió desde que abriste el editor. No se ha guardado; recarga y revisa las diferencias.", 409)
        if current["last_request"] and current["last_request"]["key"] == key:
            raise AccessError("La clave de solicitud ya se utilizó con otro contenido. Recarga el editor.", 409)
        return {"replay": False, "current": current, "logins": logins, "request": request,
                "added": sorted(set(logins) - set(current["logins"])),
                "removed": sorted(set(current["logins"]) - set(logins))}

    def preview(self, actor, text, revision, key):
        return self._proposal(self.snapshot(), actor, text, revision, key)

    def confirmation(self, actor, text, revision, key, at=None):
        at = str(int(self.clock())) if at is None else str(at)
        payload = compact({"actor": actor, "logins": parse_logins(text), "revision": revision,
                           "key": key, "at": at, "base": self.base})
        return at + "." + hmac.new(self.secret, b"web-access-preview\0" + payload.encode(), hashlib.sha256).hexdigest()

    def verify_confirmation(self, actor, text, revision, key, token):
        try:
            at, mac = token.split(".", 1)
            age = self.clock() - int(at)
            expected = self.confirmation(actor, text, revision, key, at)
            return 0 <= age <= MAX_PREVIEW_AGE and hmac.compare_digest(expected, token)
        except (ValueError, TypeError, AttributeError):
            return False

    def save(self, actor, text, revision, key, token):
        if not self.verify_confirmation(actor, text, revision, key, token):
            raise AccessError("La confirmación no corresponde a esta lista o ha caducado. Previsualiza de nuevo.", 403)
        c = None
        try:
            c = self.db.conn()
            if c.in_transaction:
                raise AccessError("No se puede guardar acceso dentro de otra transacción.", 503)
            c.execute("BEGIN IMMEDIATE")
            try:
                # Reauthorize inside the same write transaction, not just in Guard.
                proposal = self._proposal(self._snapshot(c), actor, text, revision, key)
                current = proposal["current"]
                if proposal["replay"] or proposal["logins"] == current["logins"]:
                    c.execute("COMMIT")
                    return {"revision": current["revision"], "changed": False}
                new_revision = current["revision"] + 1
                value = {"version": 1, "base": self.base, "revision": new_revision,
                         "logins": proposal["logins"], "last_request": proposal["request"]}
                c.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (SETTING, compact(value)))
                audit = {"revision": new_revision, "by": actor, "before": current["logins"],
                         "after": proposal["logins"], "request_key": key}
                # DB.event intentionally truncates general messages; access audit must not.
                c.execute("INSERT INTO events(job_id,schedule_id,at,kind,message) VALUES(NULL,NULL,?,?,?)",
                          (self.clock(), AUDIT, compact(audit)))
                c.execute("COMMIT")
                return {"revision": new_revision, "changed": True}
            except BaseException:
                # Failed COMMIT can leave SQLite's transaction active. Never expose
                # that uncommitted authority to a later request on this worker.
                try:
                    if c.in_transaction:
                        c.execute("ROLLBACK")
                except sqlite3.Error:
                    # Closing rolls back pending writes. Drop the thread-local
                    # reference first so no future request reuses this handle.
                    self.db.discard_thread_connection()
                    raise
                raise
        except sqlite3.Error:
            raise AccessError("No se pudo confirmar el guardado. Consulta la lista vigente antes de repetir.", 503) from None

    def history(self):
        rows = self.db.rows("SELECT at,message FROM events WHERE kind=? ORDER BY id DESC LIMIT 20", (AUDIT,))
        result = []
        for row in rows:
            try:
                value = json.loads(row["message"])
                if (not isinstance(value, dict) or set(value) != {"revision", "by", "before", "after", "request_key"}
                        or type(value["revision"]) is not int or value["revision"] < 1
                        or not isinstance(value["by"], str) or not isinstance(value["request_key"], str)
                        or not KEY.fullmatch(value["request_key"])
                        or any(not isinstance(value[name], list) or not value[name]
                               or not all(isinstance(identity, str) for identity in value[name])
                               for name in ("before", "after"))):
                    raise ValueError
                result.append({**value, "at": row["at"]})
            except (ValueError, TypeError, RecursionError):
                result.append({"unreadable": True, "at": row["at"]})
        return result
