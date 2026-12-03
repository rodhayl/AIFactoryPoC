"""Real inert HTTP fixture for dependency search/draft DOM regressions."""
import json
from pathlib import Path
import sys
import tempfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_dependency_catalog import env, many, editing


def main():
    out = Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='orq-dependency-') as directory, pytest.MonkeyPatch.context() as patch:
        state = env.__wrapped__(Path(directory), patch)
        old = many(state)
        client, dispatcher, sid, page = editing(state, old['task_id'])
        (out / 'edit.html').write_text(page.text)
        (out / 'identity.json').write_text(json.dumps({'old': old['task_id'], 'sid': sid}))
        assert not dispatcher.wakes and not dispatcher.launches and not state.herdr.prompts


if __name__ == '__main__':
    main()
