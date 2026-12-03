"""Render real route fixtures using only synthetic test state and inert dispatch."""
import sys
import tempfile
from pathlib import Path
import pytest

root, out = map(Path, sys.argv[1:3])
sys.path[:0] = [str(root), str(root / "tests")]
from test_orchestrator import env
from test_workspace import client, HDR
from test_windows_report_regressions import draft

out.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(prefix="orq-independent-draft-") as d, pytest.MonkeyPatch.context() as patch:
    state = env.__wrapped__(Path(d), patch)
    c, dispatch = client(state)
    fields = draft(c)
    pages = {
        "returned": c.post("/schedules/form", data={**fields, "title": "Server corrected title"}, headers=HDR),
        "next_post": c.post("/schedules/form", data={**fields, "title": "Next server correction"}, headers=HDR),
        "new": c.get("/schedules/new", headers=HDR),
    }
    for name, response in pages.items():
        assert response.status_code == 200
        (out / (name + ".html")).write_text(response.text)
    assert dispatch.wakes == 0 and not dispatch.launches

