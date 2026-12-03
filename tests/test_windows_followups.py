"""Windows QA follow-ups on synthetic state. No dispatch or provider calls."""
from pathlib import Path
from html.parser import HTMLParser
import re

import pytest

from test_review_http_independent import app, env, H, token, hidden
from test_reviews import configured, run, obs, evidence
from test_orchestrator import submit
from orchestrator.reviews import compact


class Links(HTMLParser):
    def __init__(self):
        super().__init__(); self.links = []; self.active = None
    def handle_starttag(self, tag, attrs):
        if tag == 'a': self.active = [dict(attrs).get('href'), '']
    def handle_data(self, data):
        if self.active: self.active[1] += data
    def handle_endtag(self, tag):
        if tag == 'a' and self.active: self.links.append(self.active); self.active = None


def return_link(response):
    parser = Links(); parser.feed(response.text)
    return next(href for href, text in parser.links if text.startswith('Volver a '))


@pytest.mark.parametrize('url', ['/reviews?page=abc', '/reviews?origin=bad'])
def test_inbox_error_returns_to_inbox_not_untrusted_referrer(app, url):
    env, c, jid, store = app
    before = list(env.db.conn().iterdump()), list(store.conn().iterdump())
    r = c.get(url + '&return_url=https://attacker.invalid', headers={**H, 'referer':'https://attacker.invalid'})
    assert r.status_code == 400 and return_link(r) == '/reviews'
    assert c.get(return_link(r), headers=H).status_code == 200
    assert before == (list(env.db.conn().iterdump()), list(store.conn().iterdump()))


def test_profile_error_returns_to_models(app):
    env, c, jid, store = app
    page = c.get('/review-profiles', headers=H)
    r = c.post('/review-profiles', headers=H, data={'csrf':token(page.text), 'id':'invalid'})
    assert r.status_code == 400 and return_link(r) == '/review-profiles'
    assert c.get(return_link(r), headers=H).status_code == 200


def test_preview_error_and_stale_confirmation_return_to_same_job(app):
    env, c, jid, store = app
    before = list(env.db.conn().iterdump())
    page = c.get(f'/jobs/{jid}/reviews', headers=H)
    bad = c.post(f'/jobs/{jid}/reviews/preview', headers=H, data={'csrf':token(page.text),'profile_id':'absent'})
    assert bad.status_code == 400 and return_link(bad) == f'/jobs/{jid}/reviews'
    preview = c.post(f'/jobs/{jid}/reviews/preview', headers=H, data={'csrf':token(page.text),'profile_id':'simulation'})
    post = hidden(preview.text); post.update(csrf=token(preview.text), confirmed='yes', profile_revision='999')
    stale = c.post(f'/jobs/{jid}/reviews/evaluate', headers=H, data=post)
    assert stale.status_code == 409 and return_link(stale) == f'/jobs/{jid}/reviews'
    assert c.get(return_link(stale), headers=H).status_code == 200
    assert store.history(jid) == [] and before == list(env.db.conn().iterdump())
    missing = c.get('/jobs/not-a-job/reviews', headers=H)
    assert missing.status_code == 404 and return_link(missing) == '/reviews'


def test_sidebar_models_icon_is_local_decorative_svg(app):
    _, c, _, _ = app
    page = c.get('/review-profiles', headers=H)
    system = re.search(r'<nav aria-label="Sistema">(.*?)</nav>', page.text, re.S)[1]
    model = re.search(r'<a href="/settings".*?</a>', system, re.S)[0]
    assert '<span aria-hidden="true"><svg' in model and 'focusable="false"' in model
    assert 'aria-current="page"' in model and 'Modelos de revisión' in model
    assert '<img' not in model and 'http' not in model


def test_current_review_has_explicit_freshness_in_inbox(env, tmp_path):
    from starlette.testclient import TestClient
    from test_review_http_independent import NoDispatch
    from orchestrator.web import create_app
    jid, _ = submit(env); evidence(env, jid)
    store, review = configured(env, tmp_path)
    run(review, jid, observations=obs('unknown', 'unknown'))
    c = TestClient(create_app(env.cfg, env.db, NoDispatch(), env.herdr, b'q'*32, reviewer=review), client=('127.0.0.1',5000))
    page = c.get('/reviews?origin=simulation', headers=H)
    assert page.status_code == 200 and 'Vigencia: origen sin cambios' in page.text
    receipt = env.db.job(jid)['result_json']
    env.db.update_job(jid, result_json=receipt + ' ')
    stale = c.get('/reviews?origin=simulation', headers=H)
    assert 'No usar como valoración vigente' in stale.text
    assert 'Vigencia: origen sin cambios' not in stale.text


def test_dashboard_css_contains_grid_intrinsic_width_fix():
    # Structural regression only: this is NOT a layout-engine/visual assertion.
    css = (Path(__file__).parents[1] / 'orchestrator/static/app.css').read_text()
    assert re.search(r'\.dashboard-grid>div\s*\{\s*min-width:0', css)
    narrow = css.split('@media (max-width:900px)')[-1] if '@media (max-width:900px)' in css else css.split('@media(max-width:900px)')[-1]
    assert re.search(r'\.dashboard-grid\s*\{\s*grid-template-columns:minmax\(0,1fr\)', narrow)


def test_three_criterion_windows_case_requests_evidence_not_extra_work():
    from copy import deepcopy
    from orchestrator.reviews import verdict, random_response
    from test_windows_semantic_independent import synthetic_snapshot
    s = synthetic_snapshot()
    third = deepcopy(s['criteria'][1]); third['id'] = 3; s['criteria'].append(third)
    for c in s['criteria']:
        c['observation'] = {'finding':'unknown', 'note':''}
    labels = {'criteria':{'1':'missing','2':'missing','3':'unknown'},'extra_work':'none'}
    before = compact(s)
    out = verdict(s, labels)
    assert out['progress'] == 'incomplete' and out['recommendation'] == 'propose_continuation'
    proposals = {p['criterion_id']: p for p in out['proposals']}
    assert [proposals[i]['kind'] for i in (1,2,3)] == ['continue_same_task','continue_same_task','request_evidence']
    assert 'evidencia' in proposals[3]['title'] and 'Completar' not in proposals[3]['title']
    assert len({p['key'] for p in out['proposals']}) == 3
    assert verdict(s, labels) == out
    for seed in range(256):
        result = verdict(s, random_response(s, seed))
        for proposal in result['proposals']:
            if proposal['kind'] == 'continue_same_task':
                criterion = next(c for c in result['criteria'] if c['id'] == proposal['criterion_id'])
                assert criterion['operator_finding'] == 'unmet' or criterion['model_label'] == 'missing'
        assert result['accepted'] is False and result['authority'] == 'shadow_only'
    assert compact(s) == before
