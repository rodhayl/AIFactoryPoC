#!/usr/bin/env python3
"""Local, synthetic equipment-booking example. Python 3.10+; no dependencies."""
from __future__ import annotations

import argparse
import json
import sqlite3
import uuid
from datetime import date
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HOURS = tuple(f"{hour:02d}:00" for hour in range(9, 17))
RESOURCE = "equipment-01"


def initialize(database: str) -> None:
    with sqlite3.connect(database, timeout=5) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS reservations (
          id TEXT PRIMARY KEY,
          equipment TEXT NOT NULL,
          day TEXT NOT NULL,
          start TEXT NOT NULL,
          person TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'cancelled'))
        );
        CREATE UNIQUE INDEX IF NOT EXISTS one_active_reservation
          ON reservations(equipment, day, start) WHERE status = 'active';
        """)


def valid_day(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("day must be YYYY-MM-DD")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("day must be YYYY-MM-DD")
    return value


def reserve(database: str, payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object")
    day = valid_day(payload.get("day"))
    start = payload.get("start")
    person = payload.get("person")
    if start not in HOURS:
        raise ValueError("start must be a one-hour slot from 09:00 to 16:00")
    if not isinstance(person, str) or not person.strip() or len(person.strip()) > 60:
        raise ValueError("person must contain 1 to 60 characters")
    item = {"id": uuid.uuid4().hex, "equipment": RESOURCE, "day": day,
            "start": start, "person": person.strip(), "status": "active"}
    # The database, not a prior availability check, decides the winner atomically.
    with sqlite3.connect(database, timeout=5) as db:
        db.execute("INSERT INTO reservations(id,equipment,day,start,person) VALUES(?,?,?,?,?)",
                   tuple(item[key] for key in ("id", "equipment", "day", "start", "person")))
    return item


def list_reservations(database: str, day: str) -> list[dict]:
    with sqlite3.connect(database, timeout=5) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT * FROM reservations WHERE day=? AND status='active' ORDER BY start", (day,))
        return [dict(row) for row in rows]


def cancel(database: str, reservation_id: str) -> bool:
    with sqlite3.connect(database, timeout=5) as db:
        result = db.execute("UPDATE reservations SET status='cancelled' WHERE id=? AND status='active'", (reservation_id,))
        return result.rowcount == 1


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, database: str, **kwargs):
        self.database = database
        super().__init__(*args, **kwargs)

    def log_message(self, *_):
        pass

    def reply(self, status: int, value: object = None, content_type: str = "application/json; charset=utf-8"):
        body = value if isinstance(value, bytes) else (json.dumps(value).encode() if value is not None else b"")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        target = urlsplit(self.path)
        if target.path == "/":
            return self.reply(200, Path(__file__).with_name("index.html").read_bytes(), "text/html; charset=utf-8")
        if target.path != "/api/reservations":
            return self.reply(404, {"error": "not_found"})
        try:
            day = valid_day(parse_qs(target.query).get("day", [None])[0])
            self.reply(200, {"equipment": RESOURCE, "day": day, "slots": HOURS,
                             "reservations": list_reservations(self.database, day)})
        except (ValueError, TypeError):
            self.reply(400, {"error": "invalid_day"})

    def do_POST(self):
        if self.path != "/api/reservations":
            return self.reply(404, {"error": "not_found"})
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"error": "json_required"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 2048:
                return self.reply(413, {"error": "invalid_body_size"})
            payload = json.loads(self.rfile.read(length))
            result = reserve(self.database, payload)
        except sqlite3.IntegrityError:
            return self.reply(409, {"error": "slot_taken"})
        except (ValueError, TypeError, UnicodeDecodeError):
            return self.reply(400, {"error": "invalid_reservation"})
        self.reply(201, result)

    def do_DELETE(self):
        prefix = "/api/reservations/"
        if not self.path.startswith(prefix) or len(self.path[len(prefix):]) != 32:
            return self.reply(404, {"error": "not_found"})
        if cancel(self.database, self.path[len(prefix):]):
            return self.reply(204)
        self.reply(404, {"error": "active_reservation_not_found"})


def make_server(database: str, port: int = 8765) -> ThreadingHTTPServer:
    initialize(database)
    return ThreadingHTTPServer(("127.0.0.1", port), partial(Handler, database=database))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--database", default="reservations.sqlite3")
    args = parser.parse_args()
    server = make_server(args.database, args.port)
    print(f"Open http://127.0.0.1:{server.server_port}/ | Synthetic local demo; Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
