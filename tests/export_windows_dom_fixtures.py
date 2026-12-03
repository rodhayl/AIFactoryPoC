"""Export inert, synthetic HTTP fixtures for test_windows_dom.cjs; no provider calls.

Run from the repository with its test dependencies: python tests/export_windows_dom_fixtures.py OUTPUT_DIR
"""
from pathlib import Path
import sys
import tempfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_orchestrator import env  # noqa: E402
from test_workspace import client, HDR  # noqa: E402
from test_windows_report_regressions import draft  # noqa: E402


def main():
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='orq-dom-') as directory, pytest.MonkeyPatch.context() as patch:
        state = env.__wrapped__(Path(directory), patch)
        c, dispatch = client(state)
        new = c.get('/schedules/new', headers=HDR)
        returned = c.post('/schedules/form', data={**draft(c), 'title': 'Correct title'}, headers=HDR)
        tasks = c.get('/tasks?view=list', headers=HDR)
        for name, response in [('new', new), ('returned', returned), ('tasks', tasks)]:
            assert response.status_code == 200
            (out / f'{name}.html').write_text(response.text)
        assert dispatch.wakes == 0 and not dispatch.launches


if __name__ == '__main__':
    main()
