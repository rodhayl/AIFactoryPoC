"""Independent HTTP regressions; synthetic SQLite and inert dispatcher only."""
import re

from test_orchestrator import env  # noqa: F401
from test_workspace import client, HDR, job


def csrf(text):
    return re.search(r'name="csrf" value="([^"]+)"', text)[1]


def recovery(text):
    return re.search(r'<p><a href="([^"]+)">', text)[1]


def test_inbox_invalid_page_returns_to_inbox(env):
    c, dispatcher = client(env)
    r = c.get('/reviews?page=abc', headers=HDR)
    assert r.status_code == 400
    assert recovery(r.text) == '/reviews'
    assert not dispatcher.launches and dispatcher.wakes == 0


def test_invalid_profile_returns_to_profiles(env):
    c, dispatcher = client(env)
    page = c.get('/review-profiles', headers=HDR)
    before = list(env.db.conn().iterdump())
    r = c.post('/review-profiles', headers=HDR, data={'csrf': csrf(page.text), 'id': 'qa-synthetic'})
    assert r.status_code == 400
    # Invalid profile input is now rerendered with its safe draft. A link to
    # resource limits precedes the recovery panel; it is not a redirect target.
    assert '<a href="/review-profiles">Volver a modelos de revisión</a>' in r.text
    assert '<form method="post" action="/review-profiles"' in r.text
    assert 'value="qa-synthetic"' in r.text
    assert 'No se ha guardado ni llamado al proveedor.' in r.text
    assert before == list(env.db.conn().iterdump())
    assert not dispatcher.launches and dispatcher.wakes == 0


def test_invalid_preview_returns_to_same_job_review(env):
    c, dispatcher = client(env)
    j = job(env, 'synthetic-recovery', status='succeeded')
    path = '/jobs/' + j['id'] + '/reviews'
    page = c.get(path, headers=HDR)
    r = c.post(path + '/preview', headers=HDR, data={'csrf': csrf(page.text), 'profile_id': 'does-not-exist'})
    assert r.status_code == 400
    assert recovery(r.text) == path
    assert not dispatcher.launches and dispatcher.wakes == 0


def test_invalid_evaluate_returns_to_same_job_review_not_post_endpoint(env):
    c, dispatcher = client(env)
    j = job(env, 'synthetic-evaluation', status='succeeded')
    path = '/jobs/' + j['id'] + '/reviews'
    page = c.get(path, headers=HDR)
    r = c.post(path + '/evaluate', headers=HDR, data={'csrf': csrf(page.text), 'profile_id': 'simulation',
        'profile_revision': '1', 'observations': '{}', 'scope': '{}', 'selection': 'null',
        'fingerprint': 'wrong-synthetic-preview', 'confirmed': 'yes'})
    assert r.status_code == 409
    assert recovery(r.text) == path
    assert not dispatcher.launches and dispatcher.wakes == 0
