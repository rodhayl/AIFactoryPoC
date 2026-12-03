"""Read-only projection of the existing CONTROL state/1, for any project.

No reader CLI invocation: even ``check`` writes observations. Only reads the
configured state and retained snapshots. Never claims work, fetches Git,
follows receipt source paths, or evaluates the receipt's truth.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat


MAX_STATE_BYTES = 5_000_000  # Presentation read budget, not an execution limit.
STATES = ("OBSERVED", "ACCEPTED_PENDING", "FINISHED", "UNKNOWN")


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def _text(value):
    return value if isinstance(value, str) else None


def _matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _sha(value):
    return _matches(r"[0-9a-f]{64}", value)


def _oid(value):
    return _matches(r"[0-9a-f]{40}|[0-9a-f]{64}", value)


def _read(path: Path) -> bytes:
    # Match the producer's regular-file boundary; do not block on a FIFO or
    # follow a snapshot symlink. Bounded reads also handle concurrent growth.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("not a regular retained file")
        body = stream.read(MAX_STATE_BYTES + 1)
        if len(body) > MAX_STATE_BYTES:
            raise ValueError("presentation read budget exceeded")
        return body


def _pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON key")
        obj[key] = value
    return obj


def _invalid_constant(value):
    raise ValueError("nonfinite JSON value")


def _snapshot(directory, digest):
    if not _sha(digest):
        return False
    try:
        body = _read(directory / (digest + ".snapshot"))
        return bool(body) and hashlib.sha256(body).hexdigest() == digest
    except (OSError, ValueError):
        return False


def _acceptance_valid(value):
    return (isinstance(value, dict)
            and set(value) == {"id", "executor_id", "accepted_at", "control_commit", "accepted_remote_commit"}
            and _matches(r"[0-9a-f]{32}", value.get("id"))
            and _matches(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", value.get("executor_id"))
            and isinstance(value.get("accepted_at"), str)
            and _oid(value.get("control_commit")) and _oid(value.get("accepted_remote_commit")))


def _receipt_valid(completion, control_sha, directory):
    if not (isinstance(completion, dict)
            and set(completion) == {"finished_at", "receipt", "declaration"}
            and completion.get("declaration") == "whole-assignment-completed"
            and isinstance(completion.get("finished_at"), str)):
        return False
    receipt = completion.get("receipt")
    if not (isinstance(receipt, dict) and set(receipt) == {"sha256", "source"}
            and _sha(receipt.get("sha256")) and receipt["sha256"] != control_sha):
        return False
    source = receipt.get("source")
    if not isinstance(source, dict):
        return False
    if source.get("kind") == "local-retained":
        valid = set(source) == {"kind", "path"} and isinstance(source.get("path"), str)
    elif source.get("kind") == "return-branch":
        path = source.get("path")
        valid = (set(source) == {"kind", "path", "commit", "blob"}
                 and _oid(source.get("commit")) and _oid(source.get("blob"))
                 and isinstance(path, str) and bool(path) and "\\" not in path
                 and all(p not in ("", ".", "..") for p in path.split("/"))
                 and all(ord(c) >= 32 for c in path))
    else:
        valid = False
    return valid and _snapshot(directory, receipt["sha256"])


def _project_record(key, record, directory, trusted):
    c = record if isinstance(record, dict) else {}
    acc = c.get("acceptance") if isinstance(c.get("acceptance"), dict) else {}
    result = {"sha256": key, "commit": _text(c.get("commit")), "blob": _text(c.get("blob")),
              "observed_at": _text(c.get("observed_at")), "acceptance_id": _text(acc.get("id")),
              "executor_id": _text(acc.get("executor_id")), "accepted_at": _text(acc.get("accepted_at")),
              "state": "UNKNOWN", "completion": None,
              "reason": "Estado o contrato no verificable; ejecución desconocida."}
    valid = (trusted and _sha(key) and isinstance(record, dict)
             and set(c) == {"commit", "blob", "sha256", "observed_at", "acceptance", "completion"}
             and c.get("sha256") == key and _oid(c.get("commit")) and _oid(c.get("blob"))
             and isinstance(c.get("observed_at"), str))
    if not valid:
        return result
    if not _snapshot(directory, key):
        result["reason"] = "Snapshot CONTROL ausente, ilegible o con hash distinto."
        return result
    if c["acceptance"] is None and c["completion"] is None:
        result.update(state="OBSERVED", reason="Recibido por el lector; ejecución UNKNOWN, sin aceptación registrada.")
    elif not _acceptance_valid(c["acceptance"]):
        result["reason"] = "Aceptación ausente o no compatible con el contrato del lector."
    elif c["completion"] is None:
        result.update(state="ACCEPTED_PENDING", reason="Aceptado, pendiente de cierre en este estado; no significa que no se haya ejecutado.")
    elif _receipt_valid(c["completion"], key, directory):
        comp = c["completion"]
        # Only known metadata, never arbitrary receipt bodies/source paths.
        result.update(state="FINISHED", reason="Finalización declarada por el propietario con recibo retenido íntegro; no es validación del resultado.",
                      completion={"finished_at": comp["finished_at"], "sha256": comp["receipt"]["sha256"],
                                  "source_kind": comp["receipt"]["source"]["kind"]})
    else:
        result["reason"] = "Cierre sin recibo retenido íntegro o sin declaración completa verificable."
    return result


def _unknown(error):
    return {"ok": False, "integrity": False, "compatible": False, "status": "UNKNOWN",
            "source": None, "schema": None, "controls": [], "error": error,
            "counts": {s: 0 for s in STATES}}


def read_state(path: Path | None) -> dict:
    """Read one local snapshot. Absence is UNKNOWN, never an empty backlog."""
    if path is None:
        return _unknown("No hay estado CONTROL configurado.")
    path = Path(path)
    try:
        if path.parent.is_symlink():
            return _unknown("El directorio del estado CONTROL es un enlace; lectura no verificada.")
        raw = json.loads(_read(path), object_pairs_hook=_pairs, parse_constant=_invalid_constant)
    except FileNotFoundError:
        return _unknown("No existe el estado CONTROL; no se conoce qué se recibió o ejecutó.")
    except (OSError, ValueError, RecursionError):
        return _unknown("Estado CONTROL ilegible, inválido o fuera del límite de lectura de la vista.")
    data = raw.get("data") if isinstance(raw, dict) else None
    if not isinstance(data, dict):
        return _unknown("Formato del estado CONTROL no reconocido.")
    try:
        integrity = hashlib.sha256(canonical(data)).hexdigest() == raw.get("sha256")
    except (ValueError, RecursionError):
        return _unknown("No se pudo comprobar el hash del estado CONTROL.")
    compatible = (set(raw) == {"data", "sha256"} and set(data) == {"schema", "source", "controls"}
                  and type(data.get("schema")) is int and data["schema"] == 1
                  and isinstance(data.get("source"), str) and bool(data["source"])
                  and isinstance(data.get("controls"), dict))
    entries = data.get("controls")
    controls = [_project_record(key, record, path.parent, integrity and compatible)
                for key, record in (entries.items() if isinstance(entries, dict) else ())]
    controls.sort(key=lambda c: c["observed_at"] or "", reverse=True)
    return {"ok": True, "integrity": integrity, "compatible": compatible,
            "status": "AVAILABLE" if integrity and compatible else "UNKNOWN",
            "source": _text(data.get("source")), "schema": data.get("schema"), "controls": controls,
            "counts": {s: sum(c["state"] == s for c in controls) for s in STATES}}
