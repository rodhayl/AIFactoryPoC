"""F4.3 admission policy: isolated SQLite/fake transport, no provider or agent calls."""
import json
import threading

import pytest
from starlette.testclient import TestClient

from orchestrator.review_limits import LimitError, parse_policy
from orchestrator.reviews import ReviewError, Reviewer, ReviewStore, digest, snapshot
from orchestrator.web import create_app
from test_orchestrator import env, submit
from test_review_http_independent import NoDispatch, token, hidden
from test_reviews import H, SCOPE, configured, run, response


def setup(env, tmp_path, transport=None):
    calls = []
    def fake(*args):
        calls.append(args)
        return response("met", "met")
    store, reviewer = configured(env, tmp_path, transport or fake, True)
    reviewer.limits.clock = lambda: 1794700800.0  # Fixed UTC window, not a billing fact.
    reviewer.limits.metrics = lambda _: {"memory_mb": 1000., "disk_mb": 2000., "load_per_cpu": .2}
    return store, reviewer, calls


def policy(reviewer, **fields):
    reviewer.limits.save("demo", fields, reviewer.limits.policy("demo")["revision"])


@pytest.mark.parametrize("fields", [{"max_concurrent": 0}, {"max_calls_day": True}, {"max_concurrent": 1.5},
    {"max_load_per_cpu": "NaN"}, {"max_load_per_cpu": "inf"}, {"daily_budget": "10"},
    {"currency":"USD", "daily_budget":"NaN", "call_allowance":"1"},
    {"currency":"USD", "daily_budget":"10", "call_allowance":"11"},
    {"currency":"USD", "daily_budget":"10", "call_allowance":"0.0000001"}, {"key":"secret"}])
def test_validation_no_invented_limits(fields):
    with pytest.raises(LimitError):
        parse_policy(fields)


def test_unconfigured_preserves_call_and_simulation_does_not_consume(env, tmp_path):
    store, reviewer, calls = setup(env, tmp_path)
    jid, _ = submit(env)
    assert all(v is None or v == "" for v in parse_policy({}).values())
    run(reviewer, jid)
    assert reviewer.limits.status("demo")["calls_today"] == 0
    run(reviewer, jid, "jev")
    view = reviewer.limits.status("demo")
    assert len(calls) == view["calls_today"] == 1 and view["active"] == 0
    assert view["billing"] == view["provider_quota"] == view["external_resources"] == "UNKNOWN"


def test_daily_budget_dedup_profile_revision_and_project_isolation(env, tmp_path):
    store, reviewer, calls = setup(env, tmp_path)
    policy(reviewer, currency="EUR", daily_budget="0.3", call_allowance="0.1")
    jid, _ = submit(env)
    first = run(reviewer, jid, "jev")
    assert run(reviewer, jid, "jev") == first
    for _ in range(2):
        p = store.profile("jev"); rev = p.pop("revision"); store.save_profile(p, rev)
        run(reviewer, jid, "jev")
    p = store.profile("jev"); rev = p.pop("revision"); store.save_profile(p, rev)
    with pytest.raises(ReviewError, match="Presupuesto"):
        run(reviewer, jid, "jev")
    view = reviewer.limits.status("demo")
    assert view["reserved"] == "0.3" and len(calls) == 3 and len(store.history(jid)) == 3
    assert reviewer.limits.status("other")["calls_today"] == 0
    with pytest.raises(LimitError, match="moneda"):
        policy(reviewer, currency="USD", daily_budget="1", call_allowance=".1")


def test_policy_cas_preview_change_and_replay_before_limit(env, tmp_path):
    store, reviewer, calls = setup(env, tmp_path)
    jid, _ = submit(env)
    s = snapshot(env.db, jid, scope=SCOPE)
    kwargs = dict(scope=SCOPE, fingerprint=digest(s), profile_revision=1, by="qa", confirmed=True, policy_revision=0)
    policy(reviewer, max_calls_day=1)
    with pytest.raises(ReviewError, match="límites cambiaron"):
        reviewer.evaluate(jid, "jev", None, **kwargs)
    assert not calls and not store.history(jid)
    kwargs["policy_revision"] = 1
    rid = reviewer.evaluate(jid, "jev", None, **kwargs)
    policy(reviewer, max_calls_day=1, max_concurrent=1)
    assert reviewer.evaluate(jid, "jev", None, **kwargs) == rid
    with pytest.raises(LimitError, match="cambiaron"):
        reviewer.limits.save("demo", {}, 0)
    assert len(calls) == 1


def test_concurrent_claim_atomic_and_no_execution_changes(env, tmp_path):
    entered, release = threading.Event(), threading.Event()
    def transport(*args):
        entered.set(); assert release.wait(5)
        return response("met", "met")
    store, reviewer, _ = setup(env, tmp_path, transport)
    policy(reviewer, max_concurrent=1)
    a, _ = submit(env); b, _ = submit(env, key="second-job")
    before = list(env.db.conn().iterdump())
    errors = []
    def first():
        try: run(reviewer, a, "jev")
        except BaseException as e: errors.append(e)
    t = threading.Thread(target=first); t.start()
    try:
        assert entered.wait(5)
        with pytest.raises(ReviewError, match="concurrentes"):
            run(reviewer, b, "jev")
        assert store.history(b) == []
    finally:
        release.set(); t.join(5)
    assert not errors and reviewer.limits.status("demo")["active"] == 0
    assert list(env.db.conn().iterdump()) == before


def test_timeout_restart_and_midnight_preserve_uncertain_slot_and_original_window(env, tmp_path):
    def timeout(*args): raise TimeoutError("PRIVATE")
    store, reviewer, _ = setup(env, tmp_path, timeout)
    policy(reviewer, max_concurrent=1, currency="EUR", daily_budget="2", call_allowance="1")
    a, _ = submit(env); b, _ = submit(env, key="second-job")
    rid = run(reviewer, a, "jev")
    day = reviewer.limits.status("demo")["day"]
    reopened = ReviewStore(store.path)
    again = Reviewer(env.db, reopened, allow_calls=True, transport=timeout)
    again.limits.clock = lambda: 1794787200.0
    assert run(again, a, "jev") == rid
    with pytest.raises(ReviewError, match="concurrentes"):
        run(again, b, "jev")
    row = reopened.conn().execute("SELECT * FROM review_admissions").fetchone()
    assert row["day"] == day and row["allowance"] == "1" and row["active"] == 1
    assert again.limits.status("demo")["calls_today"] == 0


def test_429_cooldown_persists_and_resumes_only_new_request(env, tmp_path):
    calls = []
    class Quota(Exception): status_code = 429
    def denied(*args): calls.append(1); raise Quota("SECRET")
    store, reviewer, _ = setup(env, tmp_path, denied)
    policy(reviewer, cooldown_429_s=60, max_calls_day=2)
    a, _ = submit(env); b, _ = submit(env, key="second-job")
    rid = run(reviewer, a, "jev")
    assert reviewer.limits.status("demo")["active"] == 0
    with pytest.raises(ReviewError, match="429"):
        run(reviewer, b, "jev")
    assert run(reviewer, a, "jev") == rid and len(calls) == 1
    reviewer.limits.clock = lambda: 1794700861.0
    run(reviewer, b, "jev")
    assert len(calls) == 2 and reviewer.limits.status("demo")["calls_today"] == 2
    assert "SECRET" not in json.dumps(store.history(a))


@pytest.mark.parametrize("field,metric,value", [("min_memory_mb","memory_mb",None), ("min_disk_mb","disk_mb",None),
    ("max_load_per_cpu","load_per_cpu",None), ("min_disk_mb","disk_mb",0), ("max_load_per_cpu","load_per_cpu",2)])
def test_resource_guard_unknown_or_threshold_blocks_before_intent(env, tmp_path, field, metric, value):
    store, reviewer, calls = setup(env, tmp_path)
    policy(reviewer, **{field:1})
    reviewer.limits.metrics = lambda _: {"memory_mb":1000, "disk_mb":1000, "load_per_cpu":.1, metric:value}
    jid, _ = submit(env)
    with pytest.raises(ReviewError, match="umbral local"):
        run(reviewer, jid, "jev")
    assert not calls and not store.history(jid)
    assert reviewer.limits.status("demo")["calls_today"] == 0


def test_unpriced_previous_calls_not_assumed_free(env, tmp_path):
    store, reviewer, _ = setup(env, tmp_path)
    a, _ = submit(env); b, _ = submit(env, key="second-job")
    run(reviewer, a, "jev")
    policy(reviewer, currency="EUR", daily_budget="10", call_allowance="1")
    with pytest.raises(ReviewError, match="sin reserva"):
        run(reviewer, b, "jev")
    reviewer.limits.clock = lambda: 1794787200.0
    run(reviewer, b, "jev")
    assert reviewer.limits.status("demo")["reserved"] == "1"


def test_corrupt_policy_and_amount_fail_closed_without_mutation(env, tmp_path):
    store, reviewer, calls = setup(env, tmp_path)
    policy(reviewer, currency="EUR", daily_budget="10", call_allowance="1")
    a, _ = submit(env); b, _ = submit(env, key="second-job")
    run(reviewer, a, "jev")
    store.conn().execute("UPDATE review_admissions SET allowance='NaN'")
    before = list(store.conn().iterdump())
    with pytest.raises(ReviewError, match="Libro"):
        run(reviewer, b, "jev")
    assert list(store.conn().iterdump()) == before and len(calls) == 1


def test_http_policy_csrf_cas_preview_and_double_post(env, tmp_path):
    store, reviewer, calls = setup(env, tmp_path)
    c = TestClient(create_app(env.cfg,env.db,NoDispatch(),env.herdr,b'q'*32,reviewer=reviewer), client=('127.0.0.1',5000))
    before = list(env.db.conn().iterdump())
    page = c.get("/settings/review-limits?project=demo", headers=H)
    assert page.status_code == 200 and "UNKNOWN" in page.text and "No se añaden valores" in page.text
    data = {"csrf":token(page.text),"project":"demo","revision":"0","max_calls_day":"1"}
    assert c.post("/settings/review-limits", headers=H, data={**data,"csrf":"bad"}).status_code == 403
    saved = c.post("/settings/review-limits", headers=H, data=data)
    assert saved.status_code == 200 and "Política guardada" in saved.text
    conflict = c.post("/settings/review-limits", headers=H, data={**data, "max_calls_day":"7"})
    assert conflict.status_code == 409 and 'name="max_calls_day" value="7"' in conflict.text
    assert 'name="revision" value="0"' in conflict.text and "Recargar política vigente" in conflict.text
    assert reviewer.limits.policy("demo")["max_calls_day"] == 1
    assert before == list(env.db.conn().iterdump()) and not calls
    a, _ = submit(env); b, _ = submit(env, key="second-job")
    for jid, expected in ((a,303),(b,409)):
        page = c.get(f"/jobs/{jid}/reviews",headers=H)
        preview = c.post(f"/jobs/{jid}/reviews/preview",headers=H,data={"csrf":token(page.text),"profile_id":"jev"})
        assert preview.status_code == 200
        post = {**hidden(preview.text),"csrf":token(preview.text),"confirmed":"yes"}
        result = c.post(f"/jobs/{jid}/reviews/evaluate",headers=H,data=post,follow_redirects=False)
        assert result.status_code == expected, result.text
        if jid == a:
            repeat = c.post(f"/jobs/{jid}/reviews/evaluate",headers=H,data=post,follow_redirects=False)
            assert repeat.headers["location"] == result.headers["location"]
    assert len(calls) == 1


def test_policy_change_during_io_does_not_erase_429_cooldown(env, tmp_path):
    store, reviewer, _ = setup(env, tmp_path)
    class Quota(Exception): status_code = 429
    def denied(*_):
        policy(reviewer)  # Operator changed config while the original call was already in flight.
        raise Quota()
    reviewer.transport = denied
    policy(reviewer, cooldown_429_s=60)
    jid, _ = submit(env)
    run(reviewer, jid, "jev")
    assert reviewer.limits.status("demo")["cooldown_until"] == 1794700860.


def test_legacy_upgrade_preserves_unknown_money_and_interrupted_effect(env, tmp_path):
    store, reviewer, _ = setup(env, tmp_path)
    jid, _ = submit(env)
    rid = run(reviewer, jid, "jev")
    store.conn().execute("DELETE FROM review_admissions")  # Recreate pre-feature persisted review, isolated fixture only.
    store.conn().execute("UPDATE reviews SET state='running',created_at=1794700800")
    reopened = ReviewStore(store.path)
    again = Reviewer(env.db, reopened, allow_calls=True, transport=lambda *_: response("met", "met"))
    again.limits.clock = lambda: 1794700800.
    row = reopened.conn().execute("SELECT * FROM review_admissions WHERE review_id=?", (rid,)).fetchone()
    assert row["allowance"] is None and row["active"] == 1 and row["outcome"] == "legacy_unknown"
    assert reopened.history(jid)[0]["state"] == "interrupted"
    policy(again, currency="EUR", daily_budget="10", call_allowance="1")
    b, _ = submit(env, key="different")
    with pytest.raises(ReviewError, match="sin reserva"):
        run(again, b, "jev")


def test_one_admission_uses_one_window_even_if_clock_crosses_midnight(env, tmp_path):
    store, reviewer, _ = setup(env, tmp_path)
    times = iter([1794787199., 1794787200., 1794787201.])
    policy(reviewer, currency="EUR", daily_budget="1", call_allowance="1")
    reviewer.limits.clock = lambda: next(times)
    jid, _ = submit(env)
    run(reviewer, jid, "jev")
    row = store.conn().execute("SELECT * FROM review_admissions").fetchone()
    assert row["day"] == reviewer.limits.day(1794787199.) and row["created_at"] == 1794787199.


def test_returned_but_invalid_format_releases_slot_not_allowance(env, tmp_path):
    store, reviewer, _ = setup(env, tmp_path, lambda *_: {})
    policy(reviewer, max_concurrent=1, currency="EUR", daily_budget="2", call_allowance="1")
    jid, _ = submit(env)
    run(reviewer, jid, "jev")
    view = reviewer.limits.status("demo")
    assert view["active"] == 0 and view["reserved"] == "1"
    assert store.history(jid)[0]["state"] == "error"
