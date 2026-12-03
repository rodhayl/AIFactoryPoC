"""Isolated tests: no real identity, Tailscale, service or agent is modified."""
from dataclasses import replace
import json
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from orchestrator.access import AccessError, AccessPolicy, AUDIT, SETTING, parse_logins
from orchestrator.db import DB


@pytest.fixture
def policy(tmp_path):
    db = DB(tmp_path / "app.sqlite")
    cfg = SimpleNamespace(allowed_logins=("owner@example.com", "other@example.com"), trading_sources=None)
    return AccessPolicy(cfg, db, b"a" * 32, clock=lambda: 1000)


def save(policy, values, revision="0", key="first_request_0001", actor="owner@example.com"):
    token = policy.confirmation(actor, values, revision, key)
    return policy.save(actor, values, revision, key, token)


def test_absent_policy_preserves_configuration_without_writing(policy):
    before = [tuple(r) for r in policy.db.rows("SELECT * FROM settings")]
    assert policy.snapshot()["logins"] == ("other@example.com", "owner@example.com")
    assert policy.snapshot()["revision"] == 0
    policy.preview("owner@example.com", "owner@example.com\nnew@example.com", "0", "first_request_0001")
    assert [tuple(r) for r in policy.db.rows("SELECT * FROM settings")] == before
    assert policy.history() == []


@pytest.mark.parametrize("text", ["", " \n", "not-an-identity", "a @b", "a@b\na@b", "a@b@c", "<x>@b", "a@b\0"])
def test_invalid_lists_rejected(text):
    with pytest.raises(AccessError):
        parse_logins(text)


def test_exact_identity_case_and_sorted_list():
    assert parse_logins(" A@example.com\n b@example.com\n") == ("A@example.com", "b@example.com")


def test_no_empty_self_removal_or_trading_invalidation(policy):
    for text in ("", "other@example.com"):
        with pytest.raises(AccessError):
            save(policy, text)
    cfg = SimpleNamespace(allowed_logins=policy.bootstrap, trading_sources=SimpleNamespace(allowed_logins=("other@example.com",)))
    protected = AccessPolicy(cfg, policy.db, policy.secret, clock=policy.clock)
    with pytest.raises(AccessError, match="Trading"):
        save(protected, "owner@example.com")
    assert protected.snapshot()["revision"] == 0


def test_save_persists_shared_authority_audit_and_replays_once(policy):
    text = "owner@example.com\nnew@example.com"
    assert save(policy, text) == {"revision": 1, "changed": True}
    assert save(policy, text) == {"revision": 1, "changed": False}
    assert len(policy.history()) == 1
    change = policy.history()[0]
    assert change["by"] == "owner@example.com" and change["revision"] == 1
    assert change["before"] == ["other@example.com", "owner@example.com"]
    assert change["after"] == ["new@example.com", "owner@example.com"]
    cfg = SimpleNamespace(allowed_logins=policy.bootstrap, trading_sources=None)
    reloaded = AccessPolicy(cfg, DB(policy.db.path), policy.secret, clock=policy.clock)
    assert reloaded.snapshot()["logins"] == ("new@example.com", "owner@example.com")
    assert reloaded.snapshot()["revision"] == 1


def test_noop_has_no_settings_write_or_audit(policy):
    assert save(policy, "owner@example.com\nother@example.com")["changed"] is False
    assert policy.snapshot()["source"] == "config"
    assert policy.history() == []


def test_stale_revision_or_reused_key_cannot_overwrite(policy):
    save(policy, "owner@example.com\nfirst@example.com")
    with pytest.raises(AccessError) as caught:
        save(policy, "owner@example.com\nsecond@example.com", key="second_request_001")
    assert caught.value.status == 409
    with pytest.raises(AccessError) as caught:
        save(policy, "owner@example.com\nsecond@example.com", revision="1")
    assert caught.value.status == 409
    assert len(policy.history()) == 1


def test_actor_removed_after_preview_is_reauthorized_in_transaction(policy):
    text = "other@example.com\nthird@example.com"
    token = policy.confirmation("other@example.com", text, "0", "other_request_001")
    policy.preview("other@example.com", text, "0", "other_request_001")
    save(policy, "owner@example.com")
    with pytest.raises(AccessError) as caught:
        policy.save("other@example.com", text, "0", "other_request_001", token)
    assert caught.value.status == 403
    assert policy.snapshot()["logins"] == ("owner@example.com",)
    assert len(policy.history()) == 1


def test_two_simultaneous_edits_have_one_cas_winner(policy):
    barrier = threading.Barrier(2)
    outcomes = []
    def worker(i):
        text = f"owner@example.com\nworker{i}@example.com"
        barrier.wait()
        try:
            outcomes.append(save(policy, text, key=f"parallel_request_{i:04d}"))
        except AccessError as exc:
            outcomes.append(exc.status)
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in threads: t.start()
    for t in threads: t.join(timeout=10)
    assert not any(t.is_alive() for t in threads)
    assert sum(isinstance(x, dict) for x in outcomes) == 1
    assert 409 in outcomes and len(policy.history()) == 1


@pytest.mark.parametrize("field", ["actor", "text", "revision", "key", "token"])
def test_confirmation_binds_exact_actor_payload_revision_and_request(policy, field):
    args = {"actor": "owner@example.com", "text": "owner@example.com\nnew@example.com",
            "revision": "0", "key": "first_request_0001"}
    args["token"] = policy.confirmation(**args)
    args[field] += "tampered"
    with pytest.raises(AccessError):
        policy.save(**args)
    assert policy.snapshot()["revision"] == 0


def test_expired_or_future_confirmation_rejected(policy):
    text = "owner@example.com"
    for timestamp in (-50000, 1001):
        token = policy.confirmation("owner@example.com", text, "0", "first_request_0001", timestamp)
        with pytest.raises(AccessError) as caught:
            policy.save("owner@example.com", text, "0", "first_request_0001", token)
        assert caught.value.status == 403


@pytest.mark.parametrize("value", ["{bad", "null", "[]", '{"version":1}', '{"logins":["intruder@example.com"]}'])
def test_corrupt_policy_never_falls_back_to_bootstrap(policy, value):
    policy.db.conn().execute("INSERT INTO settings(key,value) VALUES(?,?)", (SETTING, value))
    with pytest.raises(AccessError) as caught:
        policy.snapshot()
    assert caught.value.status == 503


def test_changed_bootstrap_or_trading_context_fails_closed(policy):
    save(policy, "owner@example.com")
    for cfg in (SimpleNamespace(allowed_logins=("replacement@example.com",), trading_sources=None),
                SimpleNamespace(allowed_logins=policy.bootstrap, trading_sources=SimpleNamespace(allowed_logins=("owner@example.com",)))):
        with pytest.raises(AccessError) as caught:
            AccessPolicy(cfg, policy.db, policy.secret).snapshot()
        assert caught.value.status == 503


def test_audit_and_list_change_are_atomic(policy):
    policy.db.conn().execute("CREATE TRIGGER reject_audit BEFORE INSERT ON events WHEN NEW.kind='web_access.changed' BEGIN SELECT RAISE(ABORT,'test audit failure'); END")
    with pytest.raises(AccessError) as caught:
        save(policy, "owner@example.com")
    assert caught.value.status == 503
    assert policy.snapshot()["revision"] == 0 and policy.history() == []


def test_audit_does_not_truncate_large_valid_list(policy):
    text = "\n".join(["owner@example.com"] + [f"operator{i:04d}@example.com" for i in range(150)])
    save(policy, text)
    assert len(policy.history()[0]["after"]) == 151
    assert len(policy.db.one("SELECT message FROM events WHERE kind=?", (AUDIT,))["message"]) > 2000


def test_unreadable_audit_is_preserved_not_hidden(policy):
    policy.db.conn().execute("INSERT INTO events(at,kind,message) VALUES(?,?,?)", (1000, AUDIT, "invalid"))
    assert policy.history() == [{"unreadable": True, "at": 1000}]


@pytest.mark.parametrize("bad_field", [{"before": None}, {"after": 123}, {"by": []}, {"revision": True}, {"request_key": []}, {"after": [None]}])
def test_malformed_audit_structure_does_not_break_editor(policy, bad_field):
    value = {"revision": 1, "by": "owner@example.com", "before": ["owner@example.com"],
             "after": ["owner@example.com"], "request_key": "first_request_0001", **bad_field}
    policy.db.conn().execute("INSERT INTO events(at,kind,message) VALUES(?,?,?)", (1000, AUDIT, json.dumps(value)))
    assert policy.history() == [{"unreadable": True, "at": 1000}]
