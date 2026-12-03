"""Functional checks for a scoped local source tree, independent of packaging."""
from contextlib import contextmanager
import hashlib
import os
import re
from pathlib import Path
import stat

from .goal_checks import snapshot, strict_json
from .goals import digest, enc, line, need, path

KINDS = {
    "browser_text": "Texto visible en el navegador",
    "api_value": "Valor de la respuesta de la API",
    "file_json": "Campo JSON del archivo",
    "file_quote": "Cita literal del documento",
}
FIELDS = ("reference", "input", "action", "kind", "target", "expected")


def contracts(rows):
    need(isinstance(rows, list) and 1 <= len(rows) <= 8, "Define entre una y ocho pruebas del objetivo.")
    checks = []
    for row in rows:
        need(isinstance(row, dict) and set(row) == set(FIELDS), "La prueba funcional está incompleta.")
        check = {k: line(row[k], 500) for k in FIELDS}
        need(check["kind"] in KINDS, "Tipo de observación desconocido.")
        if check["kind"] in ("file_json", "api_value"):
            try:
                value = strict_json(check["expected"])
            except (ValueError, RecursionError):
                value = ...
            need(type(value) in (int, str, bool, type(None)), "El valor esperado debe ser un escalar JSON.")
        if check["kind"] == "file_json":
            filename, sep, key = check["target"].partition("#")
            need(sep and key.isidentifier(), "Usa archivo.json#campo para el dato esperado.")
            path(filename)
        elif check["kind"] == "file_quote":
            path(check["target"])
        checks.append(check)
    operations = {tuple(" ".join(c[k].split()) for k in FIELDS if k != "reference") for c in checks}
    need(len(operations) == len(checks),
         "Hay pruebas funcionales repetidas aunque citen frases distintas. Prueba otra entrada o la recuperación.")
    return checks


@contextmanager
def _source_directory(repo, source):
    path(source)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(repo, flags)
    try:
        for part in source.split("/"):
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _source_entries(repo,source):
    entries = []
    total = 0
    with _source_directory(repo,source) as fd:
        def unreadable(error):
            raise error
        for base, dirs, files, directory in os.fwalk(".", dir_fd=fd, follow_symlinks=False, onerror=unreadable):
            for name in dirs + files:
                rel = str(Path(base, name))
                path(rel)
                need(len(entries) < 1024, "La carpeta de producto supera el límite de archivos.")
                before = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if stat.S_ISDIR(before.st_mode):
                    entries.append([rel, "dir"])
                    continue
                need(stat.S_ISREG(before.st_mode) and before.st_nlink == 1, "La carpeta incluye archivos especiales o enlaces.")
                total += before.st_size
                need(total <= 32 * 1024 * 1024, "La carpeta supera los 32 MiB admitidos para esta prueba.")
                raw = snapshot(repo, source + "/" + rel, limit=16*1024*1024)
                after = os.stat(name, dir_fd=directory, follow_symlinks=False)
                need((before.st_dev,before.st_ino,before.st_ctime_ns) == (after.st_dev,after.st_ino,after.st_ctime_ns),
                     "La versión cambió durante la comprobación.")
                entries.append([rel, before.st_mode & 0o111, hashlib.sha256(raw).hexdigest()])
        need(any(len(e) == 3 for e in entries), "Faltan archivos de producto en la carpeta aprobada.")
        return sorted(entries)


def fingerprint(repo, source):
    return digest(_source_entries(repo, source))


def requested_html(goal):
    # Only offer the standalone product named in the operator's original request.
    names = set(re.findall(r"(?<![\w./-])([a-zA-Z0-9][a-zA-Z0-9_-]{0,120}\.html)\b",
                           goal["objective"]+" "+goal["scope"], re.IGNORECASE | re.ASCII))
    return next(iter(names)) if len(names)==1 else None


def has_single_html(repo, source, name):
    try:
        with _source_directory(repo,source) as fd, os.scandir(fd) as files:
            first = next(files,None)
            return bool(first and first.name==name and first.is_file(follow_symlinks=False) and next(files,None) is None)
    except (OSError,ValueError):
        return False


def standalone_bytes(repo, delivery, name):
    entries = _source_entries(repo,delivery["path"])
    need(len(entries)==1 and len(entries[0])==3 and entries[0][0]==name and digest(entries)==delivery["sha"],
         "La entrega no es el HTML individual de la versión comprobada.")
    raw = snapshot(repo,delivery["path"]+"/"+name,limit=16*1024*1024)
    need(hashlib.sha256(raw).hexdigest()==entries[0][2],"El archivo cambió durante la lectura.")
    return raw


def compare(repo, workflow, task, goal, record):
    """Compare to the approved oracle; a browser/API trace is attributed to the executor."""
    source = workflow["source"]
    rev = fingerprint(repo, source)
    need(record.get("source_sha256") == rev, "El informe corresponde a otra versión de la carpeta de producto.")
    rows = []
    for check in task["checks"]:
        kind, target, expected = (check[k] for k in ("kind", "target", "expected"))
        origin = "AIO leyó el archivo"
        if kind.startswith("file_"):
            rel, _, key = target.partition("#") if kind == "file_json" else (target, "", "")
            raw = snapshot(repo, source + "/" + rel)
            if kind == "file_quote":
                passed = expected in raw.decode()
                detail = "cita presente" if passed else "cita ausente"
            else:
                data = strict_json(raw)
                value = data.get(key, ...) if isinstance(data, dict) else ...
                passed = value is not ... and enc(value) == enc(strict_json(expected))
                detail = "campo ausente" if value is ... else "valor correcto" if passed else "valor distinto"
            evidence = source + "/" + rel
        else:
            evidence = workflow["root"] + "/qa/" + task["id"] + "-" + digest(check) + ".json"
            trace = strict_json(snapshot(repo, evidence))
            need(isinstance(trace, dict) and trace.get("goal") == goal and trace.get("phase") == task["id"]
                 and trace.get("source_sha256") == rev and type(trace.get("attempt")) is int and trace["attempt"] == record["attempt"]
                 and trace.get("check") == digest(check)
                 and all(trace.get(k) == check[k] for k in ("input", "action", "target"))
                 and trace.get("source_type") in ("real", "controlled"), "Traza sin vínculo con la prueba aprobada.")
            origin = "El ejecutor midió en " + ("navegador" if kind == "browser_text" else "API")
            origin += " · " + ("banco controlado" if trace["source_type"] == "controlled" else "fuente real")
            value = trace.get("actual", ...)
            passed = value is not ... and (value == expected if kind == "browser_text" else enc(value) == enc(strict_json(expected)))
            detail = "medición ausente" if value is ... else "medición coincide" if passed else "medición distinta"
            if type(value) in (str, bool, int) and not passed:
                from .reviews import contains_secret
                display = str(value)
                if len(display) <= 200 and display.isprintable() and not contains_secret(display):
                    detail += " (" + display + ")"
        need(passed, f"{check['input']} → {check['action']} · esperado {expected} en {target} · {detail}.")
        rows.append(dict(origin=origin, target=target, expected=expected, evidence=evidence))
    need(fingerprint(repo, source) == rev, "El producto cambió durante la prueba.")
    result = dict(source_sha256=rev, functional_checks=rows)
    if (Path(repo)/".git").exists():
        from .goal_git import sha
        result["checkout_head"] = sha(repo, "HEAD")
    return result


def current_version(repo, delivery):
    try:
        return "vigente" if fingerprint(repo, delivery["path"]) == delivery["sha"] else "cambió"
    except (OSError, ValueError):
        return "sin comprobar"


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Huella de la carpeta de producto aprobada.")
    parser.add_argument("--checkout", type=Path, default=Path.cwd())
    parser.add_argument("source")
    args = parser.parse_args()
    print(fingerprint(args.checkout, args.source))
