"""Independent regression from supplied Windows evidence; fictional data, no network."""
import copy
import json
from pathlib import Path

import pytest

from orchestrator import reviews


def synthetic_snapshot():
    root = Path(reviews.__file__).resolve().parents[1]
    corpus = json.loads((root / "tests/fixtures/review_cases_v1.json").read_text())
    snapshot = copy.deepcopy(corpus["cases"][0]["snapshot"])
    snapshot["selected_scope"]["complete"] = False
    snapshot["criteria"][0]["observation"] = {"finding": "unmet", "note": "Synthetic failing check"}
    return snapshot


@pytest.mark.parametrize("label,finding", [("unknown", "unknown"), ("met", "unknown"), ("unknown", "met")])
def test_uncertain_criterion_never_becomes_work_due_to_other_failure(label, finding):
    snapshot = synthetic_snapshot()
    snapshot["criteria"][1]["observation"] = {"finding": finding, "note": "Synthetic observation"}
    result = reviews.verdict(snapshot, {"criteria": {"1": "missing", "2": label}, "extra_work": "none"})
    continuation_ids = {p.get("criterion_id") for p in result["proposals"] if p["kind"] == "continue_same_task"}
    assert 1 in continuation_ids
    assert 2 not in continuation_ids, "Unknown is not evidence of incomplete work"
    assert result["accepted"] is False
    assert result["authority"] == "shadow_only"
    assert result["automatic_evidence_verification"] is False


@pytest.mark.parametrize("label,finding", [("missing", "unknown"), ("unknown", "unmet")])
def test_supported_missing_work_remains_a_continuation_candidate(label, finding):
    snapshot = synthetic_snapshot()
    snapshot["criteria"][1]["observation"] = {"finding": finding, "note": "Synthetic failed check"}
    result = reviews.verdict(snapshot, {"criteria": {"1": "missing", "2": label}, "extra_work": "none"})
    continuation_ids = {p.get("criterion_id") for p in result["proposals"] if p["kind"] == "continue_same_task"}
    assert continuation_ids == {1, 2}
    assert result["accepted"] is False
