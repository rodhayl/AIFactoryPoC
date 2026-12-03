#!/usr/bin/env python3
"""One-shot private Git tip triage. No fetch, checkout, scheduler or dispatch.

scan retains pending observations; only ack --read-complete advances this tool's
own read checkpoint. Neither operation touches the AIO execution cursors.
Python 3.12+ and Git, Unix only (flock). No application imports or dependencies.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.parse import urlsplit

SCHEMA = "aiorchestrator-repo-observations/1"
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}")
OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
MAX_STATE = 4_000_000


class Problem(ValueError):
    """Only fixed diagnostic codes; never raw config or subprocess stderr."""


def need(value, code):
    if not value:
        raise Problem(code)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def decode(raw):
    def pairs(items):
        out = {}
        for key, value in items:
            need(key not in out, "invalid_json")
            out[key] = value
        return out
    try:
        return json.loads(raw, object_pairs_hook=pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(Problem("invalid_json")))
    except (UnicodeError, ValueError):
        raise Problem("invalid_json") from None


def valid_ref(value):
    return (isinstance(value, str) and len(value) <= 1024
            and value.startswith(("refs/heads/", "refs/tags/"))
            and re.fullmatch(r"[A-Za-z0-9_./-]+", value)
            and ".." not in value
            and all(p and not p.startswith(".") and not p.endswith((".", ".lock"))
                    for p in value.split("/")))


def valid_repository(value):
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 33 for c in value):
        return False
    if value.startswith(("https://", "ssh://")):
        try:
            p = urlsplit(value)
        except ValueError:
            return False
        return bool(p.hostname and p.path not in ("", "/") and not p.password
                    and (p.scheme == "ssh" or not p.username) and not p.query and not p.fragment)
    return bool(re.fullmatch(r"[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+:[A-Za-z0-9_./-]+", value)
                or value.startswith("/") and Path(value).is_absolute())


@dataclass(frozen=True)
class Source:
    id: str
    project: str
    repository: str
    ref: str

    def __post_init__(self):
        need(isinstance(self.id, str) and ID.fullmatch(self.id), "invalid_source_id")
        need(isinstance(self.project, str) and ID.fullmatch(self.project), "invalid_project")
        need(valid_repository(self.repository), "invalid_repository")
        need(valid_ref(self.ref), "invalid_ref")

    @property
    def binding(self):
        return digest(asdict(self))


def configuration(config=None, extra=None, settings_db=None, toml_only=False, projects=()):
    """Read only known source fields, never construct an AIO manager or DB."""
    sources = []
    def add(sid, project, url, ref):
        if not projects or project in projects:
            sources.append(Source(sid, project, url, ref))

    if config:
        path = Path(config).resolve()
        raw = tomllib.loads(path.read_text())
        channels = {}
        for row in raw.get("remote_git_channels", []):
            pid = row["project_id"]
            need(pid not in channels, "duplicate_channel")
            channels[pid] = row
        if not toml_only:
            data = Path(raw.get("storage", {}).get("data_dir", "var"))
            if not data.is_absolute():
                data = path.parent.parent / data
            db = Path(settings_db) if settings_db else data / "app.sqlite"
            need(db.is_file(), "settings_database_missing")
            # mode=ro includes committed WAL state; immutable would silently ignore it.
            try:
                with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5) as c:
                    c.execute("PRAGMA query_only=ON")
                    for key, value in c.execute("SELECT key,value FROM settings WHERE key LIKE 'remote_git_config:%'"):
                        row = decode(value)
                        need(isinstance(row, dict) and key == "remote_git_config:" + row["project_id"],
                             "invalid_saved_channel")
                        channels[row["project_id"]] = row
            except sqlite3.Error:
                raise Problem("settings_database_unreadable") from None
        for pid, row in channels.items():
            # Admission pause is NOT a reason to stop observing outstanding returns.
            for role, key in (("input", "branch"), ("results", "results_branch")):
                add("channel:" + pid + ":" + role, pid, row["remote_url"], "refs/heads/" + row[key])
        for row in raw.get("bridges", []):
            pid = row["project_id"]
            add("control:" + pid, pid, row["remote_url"], "refs/heads/" + row["branch"])
        for row in raw.get("projects", []):
            delivery = row.get("control_delivery")
            if not delivery:
                continue
            pid = row["id"]
            add("delivery:" + pid, pid, delivery["remote_url"], "refs/heads/" + delivery["branch"])
            if row.get("control_job_return"):
                ref = row["control_job_return"]["ref"]
                prefix = "refs/remotes/" + delivery["remote"] + "/"
                if ref.startswith(prefix):
                    ref = "refs/heads/" + ref[len(prefix):]
                add("finite-return:" + pid, pid, delivery["remote_url"], ref)
        # Local refs, agent states and HTTP/SSH endpoints are NOT inferred as Git remotes.
    if extra:
        raw = tomllib.loads(Path(extra).read_text())
        need(set(raw) == {"sources"}, "invalid_sources_file")
        for row in raw["sources"]:
            need(isinstance(row, dict) and not set(row) - {"id", "project", "repository", "ref", "active"},
                 "invalid_sources_file")
            need(type(row.get("active", True)) is bool, "invalid_sources_file")
            if row.get("active", True):
                add(row["id"], row["project"], row["repository"], row["ref"])
    need(config or extra, "source_configuration_required")
    need(len({s.id for s in sources}) == len(sources), "duplicate_source_id")
    need(sources, "no_selected_sources")
    return sorted(sources, key=lambda s: s.id)


class Git:
    def __init__(self, cwd, timeout=30):
        self.cwd, self.timeout = cwd, timeout
        need(type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0, "invalid_timeout")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1",
                        GIT_NO_LAZY_FETCH="1", GIT_SSH_COMMAND="ssh -o BatchMode=yes -o StrictHostKeyChecking=yes")
        self.calls = 0

    def run(self, args):
        try:
            return subprocess.run(["git", "-c", "http.followRedirects=false", "-c", "protocol.allow=never",
                                   "-c", "protocol.https.allow=always", "-c", "protocol.ssh.allow=always",
                                   "-c", "protocol.file.allow=always", *args], cwd=self.cwd,
                                  env=self.env, stdin=subprocess.DEVNULL, capture_output=True, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise Problem("git_timeout") from None
        except OSError:
            raise Problem("git_unavailable") from None

    def preflight(self):
        r = self.run(["config", "--get-regexp", r"^url\..*\.(insteadof|pushinsteadof)$"])
        need(r.returncode in (0, 1), "git_config_unreadable")
        need(not r.stdout.strip(), "git_url_rewrite_requires_reconciliation")

    def query(self, repository, refs):
        self.calls += 1
        r = self.run(["ls-remote", "--refs", "--exit-code", "--", repository, *sorted(refs)])
        need(r.returncode in (0, 2), "git_query_failed")
        need(len(r.stdout) <= 1_000_000, "git_response_too_large")
        out = {}
        try:
            for line in r.stdout.decode("ascii").splitlines():
                oid, ref = line.split("\t")
                need(OID.fullmatch(oid) and ref in refs and ref not in out, "git_response_invalid")
                out[ref] = oid
        except (UnicodeError, ValueError):
            raise Problem("git_response_invalid") from None
        return out


def private_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        s = os.fstat(f.fileno())
        need(stat.S_ISREG(s.st_mode) and s.st_uid == os.getuid() and s.st_nlink == 1
             and not s.st_mode & 0o077 and s.st_size <= MAX_STATE, "state_not_private")
        return f.read(MAX_STATE + 1)


@contextmanager
def locked_state(directory):
    directory = Path(directory).absolute()
    need(not directory.is_symlink(), "state_not_private")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    s = directory.stat()
    need(s.st_uid == os.getuid() and not s.st_mode & 0o077, "state_not_private")
    fd = os.open(directory / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        s = os.fstat(fd)
        need(stat.S_ISREG(s.st_mode) and s.st_uid == os.getuid() and s.st_nlink == 1
             and not s.st_mode & 0o077, "state_not_private")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Problem("observation_already_running") from None
        path = directory / "state.json"
        marker = directory / ".initialized"
        initialized = marker.exists() or marker.is_symlink()
        if path.exists() or path.is_symlink():
            need(initialized and private_file(marker) == (SCHEMA + "\n").encode(), "state_marker_invalid")
            envelope = decode(private_file(path))
            need(isinstance(envelope, dict) and set(envelope) == {"data", "sha256"}
                 and digest(envelope["data"]) == envelope["sha256"], "state_integrity_invalid")
            state = envelope["data"]
            need(isinstance(state, dict) and set(state) == {"schema", "sources"}
                 and state["schema"] == SCHEMA and isinstance(state["sources"], dict), "state_schema_invalid")
            for sid, row in state["sources"].items():
                need(isinstance(sid, str) and ID.fullmatch(sid) and isinstance(row, dict)
                     and set(row) == {"binding", "ack", "pending", "error", "last_ack", "sequence"}
                     and re.fullmatch("[0-9a-f]{64}", row["binding"])
                     and (row["ack"] is None or OID.fullmatch(row["ack"]))
                     and isinstance(row["last_ack"], list)
                     and all(isinstance(e, str) and re.fullmatch("[0-9a-f]{64}", e) for e in row["last_ack"])
                     and type(row["sequence"]) is int and row["sequence"] >= 0
                     and isinstance(row["pending"], list)
                     and row["error"] in (None, "git_timeout", "git_unavailable", "git_query_failed",
                                          "git_response_too_large", "git_response_invalid", "missing_ref",
                                          "source_binding_changed"),
                     "state_record_invalid")
                before, sequence = row["ack"], 0
                for p in row["pending"]:
                    need(isinstance(p, dict) and set(p) == {"event_id", "source", "project", "ref", "before", "after", "kind", "read_required", "sequence"}
                         and p["source"] == sid and p["before"] == before and OID.fullmatch(p["after"])
                         and valid_ref(p["ref"]) and p["kind"] in ("initial", "changed")
                         and p["read_required"] is True and ID.fullmatch(p["project"])
                         and type(p["sequence"]) is int and sequence < p["sequence"] <= row["sequence"]
                         and p["event_id"] == event_id(row["binding"], before, p["after"], p["sequence"]), "state_pending_invalid")
                    before, sequence = p["after"], p["sequence"]
        else:
            need(not initialized, "state_missing_requires_reconciliation")
            state = {"schema": SCHEMA, "sources": {}}
        yield state, directory
    finally:
        os.close(fd)


def persist(directory, state):
    body = canonical({"data": state, "sha256": digest(state)}) + b"\n"
    need(len(body) <= MAX_STATE, "state_capacity_exceeded")
    fd, name = tempfile.mkstemp(prefix=".state-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(body); f.flush(); os.fsync(f.fileno())
        os.replace(name, directory / "state.json")
        marker = directory / ".initialized"
        if not marker.exists():
            fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write((SCHEMA + "\n").encode()); f.flush(); os.fsync(f.fileno())
        else:
            need(private_file(marker) == (SCHEMA + "\n").encode(), "state_marker_invalid")
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def event_id(binding, before, after, sequence):
    return digest({"binding": binding, "before": before, "after": after, "sequence": sequence})


def scan(sources, state, git):
    groups, events, failed = defaultdict(list), [], False
    for source in sources:
        row = state["sources"].get(source.id)
        if row is not None and row["binding"] != source.binding:
            events.append({"kind": "error", "sources": [source.id], "code": "source_binding_changed"})
            row["error"] = "source_binding_changed"
            failed = True
            continue
        state["sources"].setdefault(source.id, dict(binding=source.binding, ack=None, pending=[], error=None, last_ack=[], sequence=0))
        groups[source.repository].append(source)
    for repository, members in sorted(groups.items()):
        try:
            tips = git.query(repository, {s.ref for s in members})
            error = None
        except Problem as exc:
            tips, error = {}, str(exc)
        errors = defaultdict(list)
        for source in members:
            row = state["sources"][source.id]
            code = error or ("missing_ref" if source.ref not in tips else None)
            if code:
                failed = True
                if row["error"] != code:
                    errors[code].append(source.id)
                row["error"] = code
                # Keep the old pending event and acknowledged checkpoint unchanged.
                continue
            recovered = row["error"] is not None
            row["error"] = None
            tip = tips[source.ref]
            before = row["pending"][-1]["after"] if row["pending"] else row["ack"]
            if tip != before:
                row["sequence"] += 1
                row["pending"].append(dict(event_id=event_id(source.binding, before, tip, row["sequence"]),
                                           source=source.id, project=source.project, ref=source.ref,
                                           before=before, after=tip, sequence=row["sequence"],
                                           kind="initial" if before is None else "changed", read_required=True))
            # Every observed tip remains durable until its directed read is acknowledged.
            events.extend(p.copy() for p in row["pending"])
            if recovered and not row["pending"]:
                events.append({"kind": "recovered", "source": source.id})
        events.extend({"kind": "error", "sources": ids, "code": code} for code, ids in sorted(errors.items()))
    return events, int(failed)


def acknowledge(state, ids):
    need(ids and all(isinstance(i, str) and re.fullmatch("[0-9a-f]{64}", i) for i in ids)
         and len(set(ids)) == len(ids), "invalid_ack_batch")
    pending = {p["event_id"]: r for r in state["sources"].values() for p in r["pending"]}
    old = {eid for r in state["sources"].values() for eid in r["last_ack"]}
    need(all(i in pending or i in old for i in ids), "ack_stale_or_unknown")
    need(all(not pending[i]["error"] for i in ids if i in pending), "ack_source_not_verified")
    changes = []
    for row in state["sources"].values():
        flags = [p["event_id"] in ids for p in row["pending"]]
        count = sum(flags)
        need(flags == [True] * count + [False] * (len(flags) - count), "ack_out_of_order")
        if count:
            changes.append((row, count))
    for row, count in changes:
        row.update(ack=row["pending"][count - 1]["after"],
                   last_ack=[p["event_id"] for p in row["pending"][:count]], pending=row["pending"][count:])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("scan", help="one finite grouped read; pending remains until ack")
    p.add_argument("--config", type=Path)
    p.add_argument("--sources", type=Path, help="explicit active source TOML, no discovery")
    p.add_argument("--settings-db", type=Path)
    p.add_argument("--toml-only", action="store_true", help="explicitly ignore GUI overrides; not effective runtime config")
    p.add_argument("--project", action="append", default=[])
    p.add_argument("--timeout", type=float, default=30)
    p.add_argument("--stats", action="store_true", help="optional metrics on stderr")
    a = sub.add_parser("ack", help="only after directed content reading and required verification succeeded")
    a.add_argument("--event", action="append", required=True)
    a.add_argument("--read-complete", action="store_true", required=True)
    for q in (p, a):
        q.add_argument("--state-dir", type=Path, required=True, help="dedicated private directory, never an AIO cursor directory")
    args = parser.parse_args(argv)
    start = time.monotonic()
    try:
        with locked_state(args.state_dir) as (state, directory):
            if args.command == "ack":
                acknowledge(state, args.event)
                persist(directory, state)
                return 0
            sources = configuration(args.config, args.sources, args.settings_db, args.toml_only, args.project)
            # Empty temporary cwd: do not load or write checkout-specific Git metadata.
            with tempfile.TemporaryDirectory(prefix="aio-repo-query-") as cwd:
                git = Git(cwd, args.timeout)
                git.preflight()
                events, code = scan(sources, state, git)
            persist(directory, state)  # output failure cannot silently acknowledge anything
            output = b"".join(canonical(event) + b"\n" for event in events)
            sys.stdout.buffer.write(output)
            if args.stats:
                print(json.dumps(dict(sources=len(sources), remote_queries=git.calls, output_bytes=len(output),
                                      seconds=round(time.monotonic() - start, 6))), file=sys.stderr)
            return code
    except (Problem, OSError, KeyError, TypeError, tomllib.TOMLDecodeError) as exc:
        code = str(exc) if isinstance(exc, Problem) else "configuration_or_state_unreadable"
        print(json.dumps({"kind": "error", "code": code}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
