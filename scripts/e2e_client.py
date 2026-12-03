#!/usr/bin/env python3
"""E2E helper: drives the real web endpoints through Tailscale Serve (not the backend directly)."""
import argparse
from html import unescape
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# The effective instance is explicit. No hardcoded product checkout or identity header.
BASE = os.environ.get("AIO_BASE_URL", "").rstrip("/")
DB = os.environ.get("AIO_DATABASE", "")


def configure(config_path):
    # Parse the maintained configuration only; do not construct a DB/dispatcher.
    from orchestrator.config import load
    global BASE, DB
    cfg = load(config_path)
    BASE, DB = cfg.public_origin.rstrip("/"), str(cfg.data_dir / "app.sqlite")


def database():
    if not DB:
        raise ValueError("Configura la instancia con --config o AIO_DATABASE")
    return sqlite3.connect(Path(DB).resolve().as_uri() + "?mode=ro", uri=True)


def endpoint(path):
    if not BASE.startswith("https://") or not path.startswith("/") or path.startswith("//"):
        raise ValueError("Se requiere el origen HTTPS privado configurado y una ruta de la misma instancia")
    return BASE + path


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


opener = urllib.request.build_opener(NoRedirect)


def get(path):
    with urllib.request.urlopen(endpoint(path), timeout=30) as r:
        return r.status, r.read().decode()


def post(path, data):
    req = urllib.request.Request(endpoint(path), data=urllib.parse.urlencode(data, doseq=True).encode(), method="POST",
                                 headers={"Origin": BASE, "Content-Type": "application/x-www-form-urlencoded"})
    try:
        r = opener.open(req, timeout=30)
        return r.status, r.headers.get("location"), r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("location"), e.read().decode()


def field(html, name):
    return unescape(re.search(rf'name="{name}" value="([^"]+)"', html).group(1))


class HiddenForm(HTMLParser):
    def __init__(self, html, action):
        super().__init__(); self.action = action; self.active = False; self.values = {}; self.feed(html)
    def handle_starttag(self, tag, pairs):
        attrs = dict(pairs)
        if tag == "form": self.active = attrs.get("action") == self.action
        if tag == "input" and self.active and attrs.get("type") == "hidden" and attrs.get("name"):
            key, value = attrs["name"], attrs.get("value", "")
            if key in ("dependencies", "weekdays"): self.values.setdefault(key, []).append(value)
            else: self.values[key] = value
    def handle_endtag(self, tag):
        if tag == "form": self.active = False


def preview_job(project, agent, title, instructions, criteria, key=None, *, machine=None, thread=None):
    """Read and validate the real GUI preview. Never enqueue, dispatch or write Git."""
    external = machine is not None
    if external and not thread:
        raise ValueError("El destino externo requiere el hilo exacto; no se descubre ni sustituye")
    path = "/machines/" + urllib.parse.quote(machine, safe="") + "/jobs" if external else "/jobs"
    code, html = get(path + ("?" + urllib.parse.urlencode({"target": "|".join((project, agent, thread))}) if external else "/new"))
    if code != 200:
        return {"code": code, "location": None, "key": key}, None, path
    data = HiddenForm(html, path + "/preview").values
    if not data.get("csrf") or not data.get("request_key"):
        raise ValueError("La página no ofrece el formulario esperado; no se envía por otra vía")
    data.update(request_key=key or data["request_key"], title=title, instructions=instructions, criteria="\n".join(criteria))
    if external: data.update(target="|".join((project, agent, thread)), delivery="now")
    else: data.update(project=project, agent=agent)
    code, loc, html = post(path + "/preview", data)
    saved = HiddenForm(html, path).values if code == 200 else None
    if code == 200 and (not saved or saved.get("request_key") != data["request_key"]):
        raise ValueError("La vista previa no conserva la identidad; no se confirma")
    return {"code": code, "location": loc, "key": data["request_key"]}, saved, path


def submit(project, agent, title, instructions, criteria, key=None, *, machine=None, thread=None):
    """Explicit submission via the same preview and final manager contract as the GUI."""
    result, data, path = preview_job(project, agent, title, instructions, criteria, key, machine=machine, thread=thread)
    if data is None: return result
    if machine is not None: data["confirm_send"] = "yes"
    code, loc, _ = post(path, data)
    return {"code": code, "location": loc, "key": data["request_key"]}


def decide(job, choice):
    _, html = get(f"/jobs/{job}")
    data = {"csrf": field(html, "csrf"), "decision_key": field(html, "decision_key"),
            "interrupt_id": field(html, "interrupt_id"), "choice": choice}
    first = post(f"/jobs/{job}/decide", data)
    second = post(f"/jobs/{job}/decide", data)  # double click on the same decision
    return {"first": first[:2], "second": second[:2]}


def status(job):
    c = database()
    j = c.execute("select status, status_detail, agent_status, blocked_reason from jobs where id=?", (job,)).fetchone()
    ev = c.execute("select kind, message from events where job_id=? order by id", (job,)).fetchall()
    it = c.execute("select kind, state, detail_json from intents where job_id=?", (job,)).fetchall()
    return {"job": j, "events": ev, "intents": it}


def wait(job, states, timeout=600):
    end = time.time() + timeout
    while time.time() < end:
        with database() as c:
            row = c.execute("select status from jobs where id=?", (job,)).fetchone()
        if row is None: return "NOT_FOUND"
        s = row[0]
        if s in states:
            return s
        time.sleep(2)
    return "TIMEOUT:" + s


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=os.environ.get("AIO_CONFIG"), help="Configuración efectiva de la instancia autorizada")
    parser.add_argument("command", choices=("preview", "submit", "decide", "status", "wait"))
    parser.add_argument("args", nargs="*")
    parser.add_argument("--machine", help="Equipo externo registrado; sin él se usa compatibilidad Herdr")
    parser.add_argument("--thread", help="Hilo nativo exacto del destino externo")
    opts = parser.parse_args(argv)
    if opts.config: configure(opts.config)
    cmd, args = opts.command, opts.args
    if cmd in ("preview", "submit"):
        if len(args) not in (5, 6): parser.error("Indica proyecto agente título instrucciones criterios[separados por |] [request_key]")
        function = preview_job if cmd == "preview" else submit
        result = function(args[0], args[1], args[2], args[3], args[4].split("|"), *(args[5:6]), machine=opts.machine, thread=opts.thread)
        print(json.dumps(result[0] if cmd == "preview" else result, ensure_ascii=False))
    elif cmd == "decide":
        if len(args) != 2: parser.error("Indica job y decisión")
        print(json.dumps(decide(args[0], args[1])))
    elif cmd == "status":
        if len(args) != 1: parser.error("Indica job")
        print(json.dumps(status(args[0]), ensure_ascii=False, indent=1))
    elif cmd == "wait":
        if len(args) not in (2, 3): parser.error("Indica job estados [timeout]")
        print(wait(args[0], args[1].split(","), int(args[2]) if len(args) > 2 else 600))


if __name__ == "__main__":
    # Running from scripts/ must resolve the checkout's pinned application modules.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    main()
