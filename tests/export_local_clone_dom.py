"""Export real local clone HTTP fixtures using only the isolated test environment."""
from pathlib import Path
import sys
import tempfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_orchestrator import env
from test_local_schedule_clone import source, opened, previewed, assert_inert
from test_scheduling import _fields, _d
from test_workspace import client, HDR


def main():
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='orq-local-clone-dom-') as directory, pytest.MonkeyPatch.context() as patch:
        state = env.__wrapped__(Path(directory), patch)
        sid = source(state, acceptance_required=True)
        c, dispatcher = client(state)
        url, get, fields = opened(c, sid)
        _, other, _ = opened(c, sid)
        preview, action, confirmed = previewed(c, {**fields, 'title': 'Corrected clone'})
        returned = c.post('/schedules/form', data=confirmed, headers=HDR)
        _, _, later = previewed(c, {**_d(_fields(returned.text)[1]), 'title': 'New server correction'})
        next_return = c.post('/schedules/form', data=later, headers=HDR)
        new = c.get('/schedules/new', headers=HDR)
        edit = c.get(f'/schedules/{sid}/edit', headers=HDR)
        saved = c.post(action, data=confirmed, headers=HDR)
        pages = {'clone': get, 'reload': c.get(url, headers=HDR), 'other': other, 'preview': preview,
                 'returned': returned, 'next_return': next_return, 'new': new, 'edit': edit, 'saved': saved}
        for name, page in pages.items():
            assert page.status_code == 200
            (out / f'{name}.html').write_text(page.text)
        assert_inert(state, dispatcher)


if __name__ == '__main__':
    main()
