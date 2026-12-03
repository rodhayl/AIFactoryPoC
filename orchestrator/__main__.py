"""Entry point: python -m orchestrator --config config/orchestrator.toml"""
from __future__ import annotations

import argparse
import fcntl
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import sys

import uvicorn
from langgraph.checkpoint.sqlite import SqliteSaver

from . import config as config_mod
from .backup import BackupError, assert_runtime_allowed
from .db import DB
from .agent_inbox import Inbox
from .bridge_manager import BridgeManager
from .remote_machines import RemoteMachineManager
from .dispatcher import Dispatcher
from .engine import Engine
from .faults import Faults
from .herdr import Herdr
from .scheduling import Scheduler
from .control_followup import ControlFollowup
from .control_job_result import ControlJobResults
from .web import create_app


def load_secret(path) -> bytes:
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(secrets.token_bytes(32))
    return path.read_bytes()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="orchestrator")
    ap.add_argument("--config", required=True)
    ap.add_argument("--check-config", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("apscheduler").setLevel(logging.WARNING)  # it logs every tick at INFO
    cfg = config_mod.load(args.config)
    if args.check_config:
        print(f"OK: {len(cfg.projects)} proyectos, {len(cfg.agents)} agentes, {cfg.host}:{cfg.port}")
        return 0
    try:
        assert_runtime_allowed(cfg.data_dir, Path(args.config).parent)
    except BackupError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    cfg.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    # One dispatcher only: a second instance would double-reserve agents.
    lock = open(cfg.data_dir / "orchestrator.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Ya hay otra instancia del orquestador en marcha", file=sys.stderr)
        return 1
    db = DB(cfg.data_dir / "app.sqlite", max_reserved_jobs=cfg.max_reserved_jobs)
    faults = Faults(cfg.data_dir / "faults.json")
    herdr = Herdr(cfg.herdr_bin, cfg.herdr_socket, cfg.herdr_timeout_s, faults)
    ck_conn = sqlite3.connect(cfg.data_dir / "checkpoints.sqlite", check_same_thread=False)
    ck_conn.execute("PRAGMA journal_mode=WAL")
    ck_conn.execute("PRAGMA synchronous=FULL")
    saver = SqliteSaver(ck_conn)
    saver.setup()
    remotes = RemoteMachineManager(cfg)
    engine = Engine(cfg, db, herdr, faults, saver, remotes=remotes)
    dispatcher = Dispatcher(db, engine, cfg.poll_interval_s)
    # Started only after the flock above: one process, one clock. The clock only enqueues.
    inbox = Inbox(db, cfg, herdr)
    bridges = BridgeManager(db, cfg, remotes=remotes)
    remotes.bind_queue(db, dispatcher.wake)
    from .local_agent_bridge import initialize_local_bridges
    initialize_local_bridges(remotes, herdr)
    followup = ControlFollowup(db, cfg)
    job_results = ControlJobResults(db, cfg)
    def refresh_passive_returns():
        try:
            followup.refresh_due()
        finally:
            try:
                job_results.refresh_due()
            finally:
                inbox.refresh_due()
    scheduler = Scheduler(db, on_enqueue=dispatcher.wake, tick_s=cfg.scheduler_tick_s, on_tick=refresh_passive_returns, on_bridge_tick=bridges.dispatch_due, on_remote_tick=remotes.refresh_due)
    preparer = reviewer = None
    if cfg.prepare_tickets or cfg.review_allow_calls:
        from .reviews import Reviewer, ReviewStore
        from .ticket_preparation import Preparer
        store = ReviewStore(cfg.data_dir / "reviews.sqlite")
        reviewer = Reviewer(db, store, allow_calls=cfg.review_allow_calls)
        preparer = Preparer(db, store, read_remote=remotes.queued_remote_job, prepare_tickets=cfg.prepare_tickets)
    app = create_app(cfg, db, dispatcher, herdr, load_secret(cfg.data_dir / "csrf.key"), scheduler,
                     inbox=inbox, bridges=bridges, remotes=remotes, reviewer=reviewer)
    with remotes.keep_wal_open():
        if preparer:
            from .goal_advice import prepare
            goal_runtime = db.goal_acp.rt
            from . import plan_critique
            goal_runtime.wake_plan_reading = preparer.wake.set
            preparer.idle_step = lambda: (plan_critique.prepare(goal_runtime) or
                (cfg.prepare_tickets and prepare(goal_runtime, store, preparer.completion)))
            preparer.start()
        dispatcher.start()
        scheduler.start()
        uvicorn.run(app, host=cfg.host, port=cfg.port, proxy_headers=False, server_header=False,
                    date_header=False, log_level="info", workers=1)
        scheduler.shutdown()
        if preparer:
            preparer.stop()
        bridges.close()
        dispatcher.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
