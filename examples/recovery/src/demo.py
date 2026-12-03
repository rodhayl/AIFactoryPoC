"""One fixed plan, one simulated executor, and an independent operator decision."""
from contextlib import contextmanager, closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import argparse
import json
import os
import sqlite3

from dependency_ids import valid_dependencies
from terminal_report import parse_native_report


PLAN = {"draft": [], "decision": ["draft"]}
CRITERIA = {"draft": "Contar las muestras de la ficha.", "decision": "Contrastar el total con el umbral de tres."}
ADAPTER = "sample-counter-v1"
SCHEMA = """
CREATE TABLE plan(approved INTEGER NOT NULL);
INSERT INTO plan VALUES (0);
CREATE TABLE cards(id TEXT PRIMARY KEY, phase TEXT NOT NULL, report_hash TEXT, accepted INTEGER DEFAULT 0);
CREATE TABLE journal(card TEXT PRIMARY KEY, executor TEXT NOT NULL, turn TEXT NOT NULL, items TEXT NOT NULL);
"""


def initialize(directory):
    seen = set()
    for card, deps in PLAN.items():
        if not valid_dependencies(deps, limit=1) or not seen.issuperset(deps):
            raise ValueError("Dependencias inválidas")
        seen.add(card)
    directory.mkdir(mode=0o700)
    with closing(sqlite3.connect(directory / "run.db")) as db, db:
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO cards(id,phase) VALUES (?,'draft')", [(card,) for card in PLAN])


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    with db:
        yield


def observed_report(db, card):
    row = db.execute("SELECT * FROM journal WHERE card=?", (card,)).fetchone()
    if row is None:
        raise ValueError("Intención sin recibo. Se requiere conciliación.")
    turn = "sample-" + card
    if row["executor"] != ADAPTER or row["turn"] != turn:
        raise ValueError("Identidad incompatible")
    report = parse_native_report(turn, "completed", json.loads(row["items"]), [CRITERIA[card]])
    if report["declared_outcome"] != "completed" or not report["declaration_consistent"]:
        raise ValueError("Informe incompatible")
    pinned = db.execute("SELECT report_hash FROM cards WHERE id=?", (card,)).fetchone()[0]
    if pinned is not None and pinned != report["report_sha256"]:
        raise ValueError("El recibo cambió después de la conciliación")
    return report


def simulate(db, card):
    if card == "draft":
        samples = ["ámbar", "azul", "verde"]
        summary = str(len(samples))
    else:
        count = int(observed_report(db, "draft")["summary"])
        summary = "Umbral alcanzado" if count >= 3 else "Por debajo del umbral"
    report = {"outcome": "completed", "summary": summary,
              "criteria": [{"id": 1, "met": True, "evidence": summary}]}
    turn = "sample-" + card
    items = [{"turnId": turn, "item": {"id": "result", "type": "agentMessage",
                                       "phase": "final_answer", "text": json.dumps(report)}}]
    with transaction(db):
        db.execute("INSERT INTO journal VALUES (?,?,?,?)", (card, ADAPTER, turn, json.dumps(items)))


def execute(db, card, interrupt):
    with transaction(db):
        if not db.execute("SELECT approved FROM plan").fetchone()[0]:
            raise ValueError("Aprueba el borrador primero")
        for dep in PLAN[card]:
            if not db.execute("SELECT accepted FROM cards WHERE id=?", (dep,)).fetchone()[0]:
                raise ValueError("Dependencia pendiente de aceptación")
        fresh = db.execute("UPDATE cards SET phase='intent' WHERE id=? AND phase='draft'", (card,)).rowcount
    if fresh:
        simulate(db, card)
        if interrupt:
            os._exit(75)  # Deliberate process exit after the executor's durable write.
    with transaction(db):
        report = observed_report(db, card)
        db.execute("UPDATE cards SET phase='received', report_hash=? WHERE id=?", (report["report_sha256"], card))
    return report


def snapshot(db):
    with db:
        db.execute("BEGIN")
        approved = bool(db.execute("SELECT approved FROM plan").fetchone()[0])
        cards = []
        for row in db.execute("SELECT id, phase, accepted FROM cards ORDER BY rowid"):
            card = row["id"]
            receipt = observed_report(db, card) if row["phase"] == "received" else None
            cards.append({**dict(row), "after": PLAN[card], "criterion": CRITERIA[card], "receipt": receipt})
        return {"approved": approved, "executor": ADAPTER, "cards": cards,
                "dispatches": db.execute("SELECT count(*) FROM journal").fetchone()[0]}


def serve(db):
    class Status(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/":
                self.send_error(404)
                return
            body = json.dumps(snapshot(db), ensure_ascii=False, indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Status) as server:
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("init", "status", "approve", "serve"):
        commands.add_parser(action)
    run = commands.add_parser("run")
    run.add_argument("card", choices=PLAN)
    run.add_argument("--interrupt-after-receipt", action="store_true")
    commands.add_parser("accept").add_argument("card", choices=PLAN)
    args = parser.parse_args()
    if args.action == "init":
        initialize(args.state)
    uri = (args.state / "run.db").resolve().as_uri() + ("?mode=ro" if args.action in {"serve", "status"} else "?mode=rw")
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        if args.action == "serve":
            return serve(db)
        if args.action == "approve":
            with transaction(db):
                db.execute("UPDATE plan SET approved=1")
        if args.action == "run":
            execute(db, args.card, args.interrupt_after_receipt)
        if args.action == "accept":
            with transaction(db):
                if not db.execute("SELECT 1 FROM cards WHERE id=? AND phase='received'", (args.card,)).fetchone():
                    raise ValueError("Falta el recibo conciliado")
                observed_report(db, args.card)
                db.execute("UPDATE cards SET accepted=1 WHERE id=?", (args.card,))
        print(json.dumps(snapshot(db), indent=2, ensure_ascii=False))
