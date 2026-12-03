"""Export synthetic HTTP fixtures for the focused schedule DOM checks."""
from pathlib import Path
import sys
import tempfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_orchestrator import env
from test_workspace import client, HDR, schedule
from test_windows_report_regressions import draft
from test_scheduling import _fields, _d


def main():
    out = Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='orq-usability-') as directory, pytest.MonkeyPatch.context() as patch:
        state = env.__wrapped__(Path(directory), patch)
        c, dispatch = client(state)
        data = {**draft(c), 'run_at':'2026-11-25T11:00', 'interval_n':'2',
                'interval_unit':'h', 'weekdays':['0','2']}
        preview = c.post('/schedules/preview', data=data, headers=HDR)
        responses = {
            'new':c.get('/schedules/new', headers=HDR),
            'daily':c.post('/schedules/form', data=data, headers=HDR),
            'error':c.post('/schedules/preview', data={**data, 'tz':'Invalid/Zone'}, headers=HDR),
            'returned':c.post('/schedules/form', data=_d(_fields(preview.text)[1]), headers=HDR),
        }
        saved = schedule(state, active=False)
        responses['edit'] = c.get(f"/schedules/{saved['id']}/edit", headers=HDR)
        for name, response in responses.items():
            assert response.status_code == (400 if name == 'error' else 200)
            (out / f'{name}.html').write_text(response.text)
        assert dispatch.wakes == 0 and not dispatch.launches and not state.herdr.prompts


if __name__ == '__main__': main()
