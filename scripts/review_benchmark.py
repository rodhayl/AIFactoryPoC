#!/usr/bin/env python3
"""Run only versioned fictional cases. No API keys, user config or real provider calls."""
import argparse
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orchestrator.review_benchmark import run_corpus

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=20261112)
    parser.add_argument("--random-runs", type=int, default=64)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = run_corpus(Path(__file__).resolve().parents[1] / "tests/fixtures/review_cases_v1.json", seed=args.seed, random_runs=args.random_runs)
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(text)
    else:
        print(text, end="")
    # Known false-attestation limit is disclosed, not hidden by altering expectations.
    totals = report["origins"]["fixture"]
    sys.exit(0 if totals["policy_matches"] == totals["evaluations"] and all(x["automatic_acceptances"] == 0 for x in report["origins"].values()) else 1)
