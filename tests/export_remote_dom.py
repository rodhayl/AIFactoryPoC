"""Synthetic static UI fixtures; no installed service and no remote connection."""
from pathlib import Path
import sys
import tempfile
import pytest
from test_orchestrator import env
from test_remote_web import ui, add, ready, send, fields
from test_workspace import HDR


def main():
    out = Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='aio-remote-ui-') as temp, pytest.MonkeyPatch.context() as patch:
        state = env.__wrapped__(Path(temp), patch)
        value = ui.__wrapped__(state); c, manager, dispatcher = value
        pages = {'new': c.get('/machines', headers=HDR)}
        add(value)
        pages['unpaired'] = c.get('/machines/linux', headers=HDR)
        pages['invalid'] = c.post('/machines/linux/action', data={**fields(pages['unpaired'], '/action'), 'action': 'shell'}, headers=HDR)
        # Fresh independent simulated machine for complete delivery screens.
        value = ui.__wrapped__(state); c, manager, dispatcher = value
        ready(value)
        pages['ready'] = c.get('/machines/linux', headers=HDR)
        send(value)
        pages['sent'] = c.get('/machines/linux/jobs', headers=HDR)
        manager.refresh_job('linux', 'job-1', 'fixture')
        pages['success'] = c.get('/machines/linux/jobs', headers=HDR)
        manager.accept_job('linux', 'job-1', 7, 'fixture', 'Synthetic evidence checked, not native execution.')
        pages['accepted'] = c.get('/machines/linux/jobs', headers=HDR)
        for name, response in pages.items():
            assert response.status_code == (400 if name == 'invalid' else 200)
            (out / (name + '.html')).write_text(response.text)
        assert not dispatcher.wakes and not dispatcher.launches and not state.herdr.prompts


if __name__ == '__main__': main()
