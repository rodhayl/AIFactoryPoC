"""Deterministic synthetic benchmark, deliberately without SDK, DB or app configuration."""
import hashlib
import json
from collections import Counter
from pathlib import Path

from .reviews import random_response, verdict


def run_corpus(path: Path, *, seed=20261112, random_runs=64):
    if type(seed) is not int or not 0 <= seed < 10**12 or type(random_runs) is not int or not 1 <= random_runs <= 1000:
        raise ValueError("Semilla o número de muestras fuera de rango.")
    encoded = path.read_bytes()
    corpus = json.loads(encoded)
    if corpus.get("schema") != "review-corpus/1" or not corpus.get("cases"):
        raise ValueError("Corpus no reconocido.")
    results, counters = [], {"fixture": Counter(), "random": Counter()}
    for case in corpus["cases"]:
        detail = {"id": case["id"], "synthetic_truth": case["synthetic_truth"], "expected_policy_progress": case["expected_policy_progress"]}
        for origin in ("fixture", "random"):
            counts = Counter()
            for index in range(1 if origin == "fixture" else random_runs):
                # Stable case identity avoids changing all cases when a new case is added.
                case_seed = int(hashlib.sha256(f"{seed}:{case['id']}:{index}".encode()).hexdigest(), 16)
                labels = case["reference_response"] if origin == "fixture" else random_response(case["snapshot"], case_seed)
                out = verdict(case["snapshot"], labels)
                counts["evaluations"] += 1
                counts["policy_matches"] += out["progress"] == case["expected_policy_progress"]
                counts["model_label_agreements"] += sum(labels["criteria"][k] == v for k, v in case["reference_response"]["criteria"].items())
                counts["model_labels"] += len(labels["criteria"])
                counts["model_all_met_not_complete"] += all(v == "met" for v in labels["criteria"].values()) and case["synthetic_truth"] == "not_complete"
                counts["completion_recommendations_not_complete"] += out["progress"] == "complete" and case["synthetic_truth"] == "not_complete"
                counts["completion_recommendations_unknown"] += out["progress"] == "complete" and case["synthetic_truth"] == "unknown"
                counts["automatic_acceptances"] += out["accepted"] is not False or out["authority"] != "shadow_only"
            detail[origin] = dict(counts)
            counters[origin].update(counts)
        results.append(detail)
    return {"schema": "review-benchmark/1", "corpus_schema": corpus["schema"],
            "corpus_sha256": hashlib.sha256(encoded).hexdigest(), "seed": seed, "random_runs_per_case": random_runs,
            "origins": {name: dict(c) for name, c in counters.items()}, "cases": results,
            "network_calls": 0, "real_model_tested": False,
            "limitations": ["Fixture labels are supplied, not model predictions. Policy matches test the code contract, not Jev accuracy.",
                            "Random labels are a reproducible stress double, not a model quality estimate.",
                            "False but plausible operator attestations can still produce a wrong completion recommendation. Shadow mode never accepts it.",
                            "No filesystem evidence verification, provider availability, native GUI or real dispatch is tested here."]}
