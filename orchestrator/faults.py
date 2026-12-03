"""Test-only fault injection, driven by a root-owned file in the data directory.

Never reachable from the web UI. Each one-shot fault is removed from the file
before it fires, so a supervised restart does not trigger it again.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path


class Faults:
    def __init__(self, path: Path, crash=None):
        self.path = path
        self._lock = threading.Lock()
        self._crash = crash or (lambda code: os._exit(code))

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _write(self, data: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.path)

    def take(self, name: str) -> bool:
        with self._lock:
            data = self._read()
            if not data.get(name):
                return False
            data.pop(name)
            self._write(data)
            return True

    def crash_if(self, name: str, code: int) -> None:
        if self.take(name):
            self._crash(code)

    def herdr_down(self) -> bool:
        until = self._read().get("herdr_down_until")
        return isinstance(until, (int, float)) and time.time() < until
