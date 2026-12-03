"""Anonymous contract fixtures: not real execution/receipt evidence."""
import hashlib
import json
import os
import socket
import subprocess

import pytest

from orchestrator import control
from orchestrator.config import Project
from test_orchestrator import env  # noqa: F401
from test_workspace import client, HDR


def digest(body):
    return hashlib.sha256(body).hexdigest()


def save(path, data):
    path.write_bytes(control.canonical({"data": data, "sha256": digest(control.canonical(data))}))


def fixture(path, state="FINISHED", source="fixture:project-alpha"):
    body = b"# Anonymous control fixture\nDo not execute.\n"
    key = digest(body)
    (path.parent / (key + ".snapshot")).write_bytes(body)
    receipt = b"Anonymous receipt fixture; not a real result.\n"
    rh = digest(receipt)
    (path.parent / (rh + ".snapshot")).write_bytes(receipt)
    record = {"commit": "a" * 40, "blob": "b" * 40, "sha256": key, "observed_at": "2026-11-12T08:00:00Z",
              "acceptance": None, "completion": None}
    if state != "OBSERVED":
        record["acceptance"] = {"id": "c" * 32, "executor_id": "fixture-owner", "accepted_at": "2026-11-12T08:01:00Z",
                                "control_commit": "a" * 40, "accepted_remote_commit": "d" * 40}
    if state == "FINISHED":
        record["completion"] = {"finished_at": "2026-11-12T08:02:00Z", "declaration": "whole-assignment-completed",
                                "receipt": {"sha256": rh, "source": {"kind": "local-retained", "path": "/not-followed/result"}}}
    data = {"schema": 1, "source": source, "controls": {key: record}}
    save(path, data)
    return data, key, rh


@pytest.mark.parametrize("state", ["OBSERVED", "ACCEPTED_PENDING", "FINISHED"])
def test_exact_contract_states_are_read_only(tmp_path, monkeypatch, state):
    path = tmp_path / "state.json"
    fixture(path, state)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    def forbidden(*args, **kwargs):
        raise AssertionError("No process or network allowed")
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    for _ in range(3):
        view = control.read_state(path)
        assert view["controls"][0]["state"] == state
        assert view["counts"][state] == 1
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    if state == "ACCEPTED_PENDING":
        assert "no significa que no se haya ejecutado" in view["controls"][0]["reason"]


@pytest.mark.parametrize("damage", ["checksum", "schema", "schema_bool", "source", "record", "control_sha", "commit", "blob",
                                   "snapshot_missing", "snapshot_corrupt", "acceptance", "acceptance_id", "completion",
                                   "declaration", "receipt_missing", "receipt_corrupt", "receipt_binding", "receipt_is_control",
                                   "receipt_source", "receipt_path", "record_extra"])
def test_incomplete_or_unverifiable_is_unknown(tmp_path, damage):
    path = tmp_path / "state.json"
    data, key, rh = fixture(path)
    record = data["controls"][key]
    if damage == "schema": data["schema"] = 2
    elif damage == "schema_bool": data["schema"] = True
    elif damage == "source": data["source"] = None
    elif damage == "record": data["controls"][key] = ["FINISHED"]
    elif damage == "control_sha": record["sha256"] = "f" * 64
    elif damage == "commit": record["commit"] = 9
    elif damage == "blob": record["blob"] = "not-a-blob"
    elif damage == "snapshot_missing": (path.parent / (key + ".snapshot")).unlink()
    elif damage == "snapshot_corrupt": (path.parent / (key + ".snapshot")).write_bytes(b"changed")
    elif damage == "acceptance": record["acceptance"] = None
    elif damage == "acceptance_id": record["acceptance"]["id"] = "partial"
    elif damage == "completion": record["completion"] = True
    elif damage == "declaration": record["completion"]["declaration"] = "ACK"
    elif damage == "receipt_missing": (path.parent / (rh + ".snapshot")).unlink()
    elif damage == "receipt_corrupt": (path.parent / (rh + ".snapshot")).write_bytes(b"changed")
    elif damage == "receipt_binding": record["completion"]["receipt"]["sha256"] = "f" * 64
    elif damage == "receipt_is_control": record["completion"]["receipt"]["sha256"] = key
    elif damage == "receipt_source": record["completion"]["receipt"]["source"]["kind"] = "unknown"
    elif damage == "receipt_path": record["completion"]["receipt"]["source"] = {"kind": "return-branch", "commit": "d" * 40, "blob": "e" * 40, "path": "../escape"}
    elif damage == "record_extra": record["secret"] = "not-rendered"
    save(path, data)
    if damage == "checksum":
        wrapper = json.loads(path.read_text()); wrapper["sha256"] = "0" * 64; path.write_text(json.dumps(wrapper))
    result = control.read_state(path)
    assert result["controls"][0]["state"] == "UNKNOWN"
    assert result["controls"][0]["completion"] is None
    assert result["counts"]["FINISHED"] == result["counts"]["ACCEPTED_PENDING"] == 0


def test_published_receipt_metadata_supported_without_git(tmp_path):
    path = tmp_path / "state.json"
    data, key, _ = fixture(path)
    data["controls"][key]["completion"]["receipt"]["source"] = {
        "kind": "return-branch", "commit": "d" * 40, "blob": "e" * 40, "path": "docs/result.json"}
    save(path, data)
    assert control.read_state(path)["controls"][0]["state"] == "FINISHED"


@pytest.mark.parametrize("raw", [b"[]", b"{", b'{"data":{"schema":1,"schema":2}}', b'{"data": NaN}', b"\xff"])
def test_invalid_json_is_unknown(tmp_path, raw):
    path = tmp_path / "state.json"; path.write_bytes(raw)
    assert control.read_state(path)["status"] == "UNKNOWN"


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "oversize", "directory_link"])
def test_nonregular_and_oversized_state_is_unknown(tmp_path, monkeypatch, kind):
    original = tmp_path / "original.json"; fixture(original)
    path = tmp_path / "state.json"
    if kind == "symlink": path.symlink_to(original)
    elif kind == "hardlink": os.link(original, path)
    elif kind == "fifo": os.mkfifo(path)
    elif kind == "oversize":
        path.write_bytes(original.read_bytes()); monkeypatch.setattr(control, "MAX_STATE_BYTES", 20)
    else:
        directory = tmp_path / "linked"; directory.symlink_to(tmp_path, target_is_directory=True); path = directory / "original.json"
    assert control.read_state(path)["status"] == "UNKNOWN"


def test_missing_state_does_not_create_directories(tmp_path):
    path = tmp_path / "absent" / "state.json"
    assert control.read_state(path)["status"] == "UNKNOWN"
    assert control.read_state(None)["status"] == "UNKNOWN"
    assert not path.parent.exists()


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_nonregular_receipt_cannot_finish(tmp_path, kind):
    path = tmp_path / "state.json"
    _, _, rh = fixture(path)
    snapshot = tmp_path / (rh + ".snapshot")
    body = snapshot.read_bytes()
    snapshot.unlink()
    original = tmp_path / "original-receipt"
    original.write_bytes(body)
    if kind == "symlink": snapshot.symlink_to(original)
    elif kind == "hardlink": os.link(original, snapshot)
    else: os.mkfifo(snapshot)
    assert control.read_state(path)["controls"][0]["state"] == "UNKNOWN"


def test_corrupt_metadata_does_not_crash_sort_or_escape_paths(tmp_path):
    path = tmp_path / "state.json"
    data, key, _ = fixture(path)
    data["controls"]["../../outside"] = {"observed_at": [1], "acceptance": True}
    save(path, data)
    view = control.read_state(path)
    assert len(view["controls"]) == 2
    assert view["counts"]["UNKNOWN"] == 1


def test_generic_projects_and_http_are_read_only_and_escape_untrusted_metadata(env):
    state = env.proj / "state.json"
    data, key, _ = fixture(state, source="fixture:<script>alert(1)</script>")
    data["controls"][key]["completion"]["receipt"]["source"]["path"] = "/never/display/private/receipt"
    save(state, data)
    for pid in ("alpha", "beta"):
        env.cfg.projects[pid] = Project(pid, pid.upper(), env.proj, "control", state)
    c, dispatcher = client(env)
    before = list(env.db.conn().iterdump())
    files = {p.name: p.read_bytes() for p in env.proj.iterdir()}
    for pid in ("alpha", "beta"):
        for _ in range(2):
            response = c.get(f"/projects/{pid}/control", headers=HDR)
            assert response.status_code == 200
            assert 'data-control-state="FINISHED"' in response.text
            assert "&lt;script&gt;" in response.text and "<script>alert" not in response.text
            assert "no es validación del resultado" in response.text
            assert "/never/display/private/receipt" not in response.text
            assert '<form' not in response.text
            assert c.post(f"/projects/{pid}/control", headers=HDR).status_code in (403, 405)
    assert list(env.db.conn().iterdump()) == before
    assert files == {p.name: p.read_bytes() for p in env.proj.iterdir()}
    assert dispatcher.wakes == 0 and dispatcher.launches == [] and not env.herdr.prompts


def test_absent_state_http_unknown_not_empty_backlog(env):
    env.cfg.projects["alpha"] = Project("alpha", "ALPHA", env.proj, "control", env.proj / "absent.json")
    c, dispatcher = client(env)
    response = c.get("/projects/alpha/control", headers=HDR)
    assert response.status_code == 200
    assert "UNKNOWN" in response.text and "no se conoce qué se recibió o ejecutó" in response.text
    assert "No volver a ejecutar por esta ausencia" in response.text
    assert not dispatcher.launches and not env.herdr.prompts
