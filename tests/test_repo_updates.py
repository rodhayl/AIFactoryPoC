"""Isolated real-Git contract tests; no network, host or application mutation."""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts/repo_updates.py"
spec = importlib.util.spec_from_file_location("repo_updates", SCRIPT)
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True).stdout.decode().strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    # Ignore developer/global settings in the isolated test, never change them.
    home = tmp_path / "home"; home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    r = tmp_path / "checkout"; r.mkdir()
    git(r, "init", "-b", "requests")
    git(r, "config", "user.email", "fixture@example.invalid")
    git(r, "config", "user.name", "Fixture")
    (r / "data.txt").write_text("private artifact not emitted\n")
    git(r, "add", "."); git(r, "commit", "-m", "initial")
    git(r, "branch", "results")
    return r


def source(repo, sid="one", ref="requests", project="aio"):
    return m.Source(sid, project, str(repo), "refs/heads/" + ref)


def empty():
    return {"schema": m.SCHEMA, "sources": {}}


def snapshot(path):
    return {str(p.relative_to(path)): p.read_bytes() for p in path.rglob("*") if p.is_file()}


def test_grouped_real_git_no_checkout_changes_and_explicit_ack(repo, tmp_path):
    before = snapshot(repo)
    sources = [source(repo), source(repo, "two", "results"), source(repo, "alias")]
    state = empty(); client = m.Git(tmp_path)
    client.preflight()
    events, code = m.scan(sources, state, client)
    assert code == 0 and client.calls == 1 and len(events) == 3
    assert all(e["read_required"] and e["kind"] == "initial" for e in events)
    assert all(r["ack"] is None for r in state["sources"].values())
    again, _ = m.scan(sources, state, client)
    assert events == again  # failed/not-yet-performed content read is not acknowledged
    m.acknowledge(state, [e["event_id"] for e in events])
    m.acknowledge(state, [e["event_id"] for e in events])  # replay is harmless
    assert m.scan(sources, state, client) == ([], 0)
    assert snapshot(repo) == before  # includes HEAD, refs, index and all Git metadata


def test_separate_cursors_and_pending_survives_move_and_revert(repo, tmp_path):
    state = empty(); client = m.Git(tmp_path); sources = [source(repo), source(repo, "two", "results")]
    events, _ = m.scan(sources, state, client)
    m.acknowledge(state, [e["event_id"] for e in events])
    old = git(repo, "rev-parse", "HEAD")
    (repo / "data.txt").write_text("new artifact")
    git(repo, "commit", "-am", "change")
    changed, _ = m.scan(sources, state, client)
    assert len(changed) == 1 and changed[0]["before"] == old
    pending = changed[0].copy()
    git(repo, "update-ref", "refs/heads/requests", old)
    output, _ = m.scan(sources, state, client)
    assert output[0] == pending and output[1]["after"] == old
    assert state["sources"]["one"]["ack"] == old
    m.acknowledge(state, [pending["event_id"]])
    reverted, _ = m.scan(sources, state, client)
    assert reverted[0]["after"] == old and reverted[0]["before"] == pending["after"]
    assert state["sources"]["two"]["pending"] == []


def test_failed_source_does_not_hide_healthy_and_recovery(repo, tmp_path):
    good, bad = source(repo), source(repo, "bad", "absent")
    state = empty(); client = m.Git(tmp_path)
    events, code = m.scan([good, bad], state, client)
    assert code == 1 and {e["kind"] for e in events} == {"initial", "error"}
    m.acknowledge(state, [events[0]["event_id"]])
    assert m.scan([good, bad], state, client) == ([], 1)  # identical error dedup, exit remains nonzero
    git(repo, "branch", "absent")
    events, code = m.scan([good, bad], state, client)
    assert code == 0 and len(events) == 1 and events[0]["source"] == "bad"


def test_error_cannot_advance_ack_or_destroy_pending(repo):
    state = empty(); src = source(repo)
    ok = SimpleNamespace(query=lambda *a: {src.ref: "a" * 40})
    events, _ = m.scan([src], state, ok)
    def fail(*a): raise m.Problem("git_timeout")
    output, code = m.scan([src], state, SimpleNamespace(query=fail))
    assert code == 1 and output[0]["code"] == "git_timeout"
    with pytest.raises(m.Problem, match="ack_source_not_verified"):
        m.acknowledge(state, [events[0]["event_id"]])
    assert state["sources"][src.id]["pending"] == events
    assert m.scan([src], state, ok)[0] == events
    m.acknowledge(state, [events[0]["event_id"]])


def test_all_observed_tips_survive_restart_until_ordered_read_ack(repo, tmp_path):
    src = source(repo); tip = ["a" * 40]
    client = SimpleNamespace(query=lambda *args: {src.ref: tip[0]})
    directory = tmp_path / "state"
    with m.locked_state(directory) as (state, path):
        initial, _ = m.scan([src], state, client)
        m.acknowledge(state, [initial[0]["event_id"]])
        tip[0] = "b" * 40; b, _ = m.scan([src], state, client)
        tip[0] = "c" * 40; bc, _ = m.scan([src], state, client)
        assert [e["after"] for e in bc] == ["b" * 40, "c" * 40]
        m.persist(path, state)
    with m.locked_state(directory) as (state, path):
        with pytest.raises(m.Problem, match="ack_out_of_order"):
            m.acknowledge(state, [bc[1]["event_id"]])
        m.acknowledge(state, [b[0]["event_id"]])
        tip[0] = "b" * 40; cb, _ = m.scan([src], state, client)
        assert [e["after"] for e in cb] == ["c" * 40, "b" * 40]
        assert len({e["event_id"] for e in bc + cb}) == 3
        m.persist(path, state)
    with m.locked_state(directory) as (state, path):
        assert [e["after"] for e in state["sources"][src.id]["pending"]] == ["c" * 40, "b" * 40]
        ids = [e["event_id"] for e in cb]
        m.acknowledge(state, ids); m.acknowledge(state, ids)
        assert m.scan([src], state, client) == ([], 0)
        assert state["sources"][src.id]["ack"] == "b" * 40


def test_unknown_ack_batch_and_source_rebinding_are_atomic(repo):
    state = empty(); src = source(repo)
    events, _ = m.scan([src], state, SimpleNamespace(query=lambda *a: {src.ref: "a" * 40}))
    before = json.dumps(state, sort_keys=True)
    with pytest.raises(m.Problem, match="ack_stale_or_unknown"):
        m.acknowledge(state, [events[0]["event_id"], "f" * 64])
    assert json.dumps(state, sort_keys=True) == before
    def forbidden(*a): pytest.fail("changed binding must not query another destination")
    output, code = m.scan([source(repo, ref="results")], state, SimpleNamespace(query=forbidden))
    assert code == 1 and output[0]["code"] == "source_binding_changed"
    assert state["sources"][src.id]["pending"] == events
    assert state["sources"][src.id]["ack"] is None
    with pytest.raises(m.Problem, match="ack_source_not_verified"):
        m.acknowledge(state, [events[0]["event_id"]])


def test_state_atomic_private_restart_and_concurrent_lock(tmp_path, repo):
    directory = tmp_path / "observations"; src = source(repo)
    with m.locked_state(directory) as (state, path):
        events, _ = m.scan([src], state, SimpleNamespace(query=lambda *a: {src.ref: "a" * 40}))
        m.persist(path, state)
        with pytest.raises(m.Problem, match="observation_already_running"):
            with m.locked_state(directory): pass
    with m.locked_state(directory) as (state, path):
        assert state["sources"][src.id]["pending"] == events
        m.acknowledge(state, [events[0]["event_id"]]); m.persist(path, state)
    assert (directory / "state.json").stat().st_mode & 0o077 == 0
    assert directory.stat().st_mode & 0o077 == 0
    (directory / "state.json").unlink()
    with pytest.raises(m.Problem, match="state_missing"):
        with m.locked_state(directory): pass


def test_failed_replace_keeps_old_state(tmp_path, monkeypatch):
    with m.locked_state(tmp_path / "state") as (state, path):
        m.persist(path, state); before = (path / "state.json").read_bytes()
        def fail(*a): raise OSError("simulated interruption")
        monkeypatch.setattr(m.os, "replace", fail)
        with pytest.raises(OSError): m.persist(path, state)
        assert (path / "state.json").read_bytes() == before
        assert not list(path.glob(".state-*"))


@pytest.mark.parametrize("corruption", ["checksum", "duplicate", "symlink", "missing-marker"])
def test_corrupt_state_never_resets(tmp_path, corruption):
    directory = tmp_path / "state"
    with m.locked_state(directory) as (state, path): m.persist(path, state)
    p = directory / "state.json"
    if corruption == "checksum": p.write_text('{"data":{},"sha256":"wrong"}')
    elif corruption == "duplicate": p.write_text('{"data":{},"data":{},"sha256":"wrong"}')
    elif corruption == "symlink":
        p.rename(directory / "retained"); p.symlink_to(directory / "retained")
    else: (directory / ".initialized").unlink()
    with pytest.raises((m.Problem, OSError)):
        with m.locked_state(directory): pass


@pytest.mark.parametrize("url", ["https://token@host/private", "https://host/repo?token=x", "ext::sh evil", "--upload-pack=x", "https://[bad/repo"])
def test_reject_credential_or_executable_urls(url):
    with pytest.raises(m.Problem): m.Source("source", "aio", url, "refs/heads/requests")


@pytest.mark.parametrize("ref", ["HEAD", "refs/remotes/origin/x", "refs/heads/a..b", "refs/heads/.secret", "refs/heads/a.lock", "refs/heads/a b"])
def test_reject_nonexact_refs(repo, ref):
    with pytest.raises(m.Problem): m.Source("source", "aio", str(repo), ref)


def test_saved_gui_configuration_overrides_toml_and_reads_wal(tmp_path, repo):
    root = tmp_path / "app"; (root / "config").mkdir(parents=True); (root / "var").mkdir()
    config = root / "config/orchestrator.toml"
    config.write_text('[[remote_git_channels]]\nproject_id="aio"\nremote_url="'+str(repo)+'"\nbranch="obsolete"\nresults_branch="results"\nenabled=false\n')
    db = root / "var/app.sqlite"
    with sqlite3.connect(db) as c:
        c.execute("PRAGMA journal_mode=WAL"); c.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)"); c.commit()
        row = dict(project_id="aio", remote_url=str(repo), branch="requests", results_branch="results", enabled=False)
        c.execute("INSERT INTO settings VALUES (?,?)", ("remote_git_config:aio", json.dumps(row))); c.commit()
        original = list(c.execute("SELECT * FROM settings"))
        assert {s.ref for s in m.configuration(config)} == {"refs/heads/requests", "refs/heads/results"}
        assert list(c.execute("SELECT * FROM settings")) == original
        assert "refs/heads/obsolete" in {s.ref for s in m.configuration(config, toml_only=True)}
    missing = root / "missing.sqlite"
    with pytest.raises(m.Problem, match="settings_database_missing"):
        m.configuration(config, settings_db=missing)


def test_explicit_selection_no_automatic_discovery(tmp_path, repo):
    extra = tmp_path / "sources.toml"
    extra.write_text('[[sources]]\nid="a"\nproject="aio"\nrepository="'+str(repo)+'"\nref="refs/heads/results"\n'
                     '[[sources]]\nid="off"\nproject="other"\nrepository="'+str(repo)+'"\nref="refs/heads/requests"\nactive=false\n')
    assert [s.id for s in m.configuration(extra=extra)] == ["a"]
    with pytest.raises(m.Problem, match="no_selected_sources"):
        m.configuration(extra=extra, projects=["unknown"])


def test_control_return_tracking_ref_uses_its_explicit_delivery_remote(tmp_path):
    config = tmp_path / "orchestrator.toml"
    config.write_text('[[projects]]\nid="trading"\n[projects.control_delivery]\nremote="origin"\n'
                      'remote_url="ssh://git@host.example/private/repo.git"\nbranch="control"\n'
                      '[projects.control_job_return]\nref="refs/remotes/origin/work/results"\n')
    rows = m.configuration(config, toml_only=True)
    assert {s.ref for s in rows} == {"refs/heads/control", "refs/heads/work/results"}
    config.write_text(config.read_text().replace("refs/remotes/origin/", "refs/remotes/other/"))
    with pytest.raises(m.Problem, match="invalid_ref"):
        m.configuration(config, toml_only=True)


def test_git_errors_are_sanitized_and_timeout_finite(tmp_path, monkeypatch):
    client = m.Git(tmp_path, 1)
    def bad(*a, **kw):
        assert kw["stdin"] == subprocess.DEVNULL and kw["timeout"] == 1
        return SimpleNamespace(returncode=128, stdout=b"", stderr=b"SECRET credential and private path")
    monkeypatch.setattr(m.subprocess, "run", bad)
    with pytest.raises(m.Problem, match="^git_query_failed$"): client.query("https://host/repo", {"refs/heads/main"})
    def timeout(*a, **kw): raise subprocess.TimeoutExpired("SECRET", 1)
    monkeypatch.setattr(m.subprocess, "run", timeout)
    with pytest.raises(m.Problem, match="^git_timeout$"): client.query("https://host/repo", {"refs/heads/main"})


def test_rewrite_preflight_and_malformed_remote_output(tmp_path, monkeypatch):
    client = m.Git(tmp_path)
    monkeypatch.setattr(client, "run", lambda args: SimpleNamespace(returncode=0, stdout=b"url.x.insteadof y\n"))
    with pytest.raises(m.Problem, match="git_url_rewrite"): client.preflight()
    for stdout in (b"bad\trefs/heads/main\n", b"a" * 40 + b"\trefs/heads/other\n", (b"a" * 40 + b"\trefs/heads/main\n") * 2):
        monkeypatch.setattr(client, "run", lambda args: SimpleNamespace(returncode=0, stdout=stdout))
        with pytest.raises(m.Problem, match="git_response_invalid"):
            client.query("https://host/repo", {"refs/heads/main"})


def test_cli_scan_ack_silent_after_read(repo, tmp_path):
    sources = tmp_path / "sources.toml"
    sources.write_text('[[sources]]\nid="a"\nproject="aio"\nrepository="'+str(repo)+'"\nref="refs/heads/requests"\n')
    state = tmp_path / "state"
    command = [sys.executable, str(SCRIPT), "scan", "--sources", str(sources), "--state-dir", str(state), "--stats"]
    first = subprocess.run(command, capture_output=True, check=True)
    event = json.loads(first.stdout)
    assert json.loads(first.stderr)["remote_queries"] == 1
    subprocess.run([sys.executable, str(SCRIPT), "ack", "--state-dir", str(state), "--event", event["event_id"], "--read-complete"], check=True)
    second = subprocess.run(command, capture_output=True, check=True)
    assert second.stdout == b"" and json.loads(second.stderr)["output_bytes"] == 0
