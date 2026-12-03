"""Finite local comparison, not a network or connector latency claim."""
import importlib.util
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

spec = importlib.util.spec_from_file_location("repo_updates", Path(__file__).parents[1] / "scripts/repo_updates.py")
m = importlib.util.module_from_spec(spec); sys.modules[spec.name] = m; spec.loader.exec_module(m)


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout.decode().strip()


def trial(sources, cwd, state, grouped):
    client = m.Git(cwd); start = time.perf_counter(); client.preflight()
    if grouped:
        events, code = m.scan(sources, state, client)
        assert code == 0
    else:
        events = [{"source": s.id, "project": s.project, "ref": s.ref,
                   "tip": client.query(s.repository, {s.ref})[s.ref]} for s in sources]
    body = b"".join(m.canonical(e) + b"\n" for e in events)
    return {"seconds": time.perf_counter() - start, "remote_queries": client.calls,
            "output_bytes": len(body), "jsonl_rows": len(events)}


def main():
    with tempfile.TemporaryDirectory(prefix="aio-tip-comparison-") as td:
        root = Path(td); home = root / "home"; home.mkdir()
        os.environ["HOME"] = str(home); os.environ["XDG_CONFIG_HOME"] = str(home / "config")
        sources = []
        for i in range(3):
            repo = root / str(i); repo.mkdir(); git(repo, "init", "-b", "input")
            git(repo, "config", "user.name", "Fixture"); git(repo, "config", "user.email", "fixture@example.invalid")
            (repo / "artifact").write_text("fixture"); git(repo, "add", "."); git(repo, "commit", "-m", "fixture")
            for ref in ("results", "code"): git(repo, "branch", ref)
            sources.extend(m.Source(f"project{i}:{ref}", f"project{i}", str(repo), "refs/heads/" + ref)
                           for ref in ("input", "results", "code"))
        state = {"schema": m.SCHEMA, "sources": {}}
        events, code = m.scan(sources, state, m.Git(root)); assert code == 0
        m.acknowledge(state, [e["event_id"] for e in events])  # fixture-only simulated completed reads
        results = {}
        for label, grouped in (("per_ref_tip_snapshot_proxy", False), ("grouped_acknowledged_unchanged", True)):
            runs = [trial(sources, root, state, grouped) for _ in range(7)]
            results[label] = {"median_seconds": statistics.median(r["seconds"] for r in runs),
                              "minimum_seconds": min(r["seconds"] for r in runs),
                              **{k: runs[0][k] for k in ("remote_queries", "output_bytes", "jsonl_rows")}}
        repo = root / "0"; (repo / "artifact").write_text("changed")
        git(repo, "commit", "-am", "changed")
        results["grouped_one_pending_change"] = trial(sources, root, state, True)
        results["grouped_same_change_unread"] = trial(sources, root, state, True)
        results["scope"] = {"repos": 3, "refs": 9, "repetitions": 7, "network": False,
                            "tokens_measured": False, "legacy_proxy_not_connector_benchmark": True,
                            "content_reads_and_ack_cost_excluded": True}
        print(json.dumps(results, indent=2))


if __name__ == "__main__": main()
