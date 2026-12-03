"""Export real server-rendered Settings fixtures with isolated synthetic state."""
from pathlib import Path
import sys
import tempfile
import pytest

from test_orchestrator import env
from test_review_http_independent import app, H, token


def main():
    out = Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='orq-settings-dom-') as directory, pytest.MonkeyPatch.context() as patch:
        root = Path(directory)
        state = env.__wrapped__(root, patch)
        state, c, jid, store = app.__wrapped__(state, root)
        before = list(state.db.conn().iterdump())
        new = c.get('/settings/models', headers=H)
        values = dict(csrf=token(new.text), revision='0', id='generic', label='Synthetic generic profile',
            provider='litellm', mode='completion', model='anthropic/claude-sonnet-4-5', api_base='',
            key_env='AIORQ_MODEL_SYNTHETIC_HTTP', timeout_s='30', max_tokens='2000')
        saved = c.post('/settings/models', headers=H, data=values)
        assert saved.status_code == 200
        edited = c.get('/settings/models?edit=generic', headers=H)
        for name, response in [('new', new), ('edited', edited)]:
            assert response.status_code == 200
            (out / f'{name}.html').write_text(response.text)
        assert list(state.db.conn().iterdump()) == before and store.history(jid) == []


if __name__ == '__main__':
    main()
