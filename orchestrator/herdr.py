"""Thin wrapper over the official Herdr CLI (socket API). No terminal is exposed."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import Any

from .faults import Faults


class HerdrError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class HerdrUnavailable(HerdrError):
    """The CLI could not reach the server; no request was delivered."""


class HerdrTimeout(HerdrError):
    """The CLI did not answer in time; the request may or may not have been applied."""


ROLLOUT_RE = re.compile(r"/sessions/.*rollout-[^/]*?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$")
UNAVAILABLE_CODES = {"server_not_running", "connection_failed", "socket_not_found", "exec_failed"}


class Herdr:
    def __init__(self, bin_path: str, socket_path: str, timeout_s: float, faults: Faults | None = None):
        self.bin = bin_path
        self.socket = socket_path
        self.timeout_s = timeout_s
        self.faults = faults

    def _env(self) -> dict[str, str]:
        sock = self.socket
        if self.faults and self.faults.herdr_down():
            sock = "/nonexistent/orq-fault-injected.sock"
        # Deliberately minimal: no inherited HERDR_PANE_ID/--current context, no credentials.
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/root"),
            "LANG": "C.UTF-8",
            "HERDR_SOCKET_PATH": sock,
        }

    def call(self, *args: str, timeout: float | None = None, raw: bool = False) -> Any:
        try:
            p = subprocess.run(
                [self.bin, *args], capture_output=True, text=True,
                timeout=timeout or self.timeout_s, env=self._env(),
            )
        except subprocess.TimeoutExpired:
            raise HerdrTimeout("timeout", f"herdr {' '.join(args[:2])} no respondió a tiempo")
        except OSError as e:
            raise HerdrUnavailable("exec_failed", str(e))
        if p.returncode == 0:
            if raw:
                return p.stdout
            try:
                return json.loads(p.stdout)
            except ValueError:
                raise HerdrError("bad_output", p.stdout[:200])
        code, msg = "unknown_error", (p.stderr or p.stdout).strip()[:300]
        for stream in (p.stderr, p.stdout):
            try:
                err = json.loads(stream.strip().splitlines()[-1])["error"]
                code, msg = err.get("code", code), err.get("message", msg)
                break
            except (ValueError, KeyError, IndexError, TypeError):
                continue
        if code in UNAVAILABLE_CODES:
            raise HerdrUnavailable(code, msg)
        raise HerdrError(code, msg)

    def agent_get(self, name: str, *, timeout: float | None = None) -> dict | None:
        try:
            return self.call("agent", "get", name, timeout=timeout)["result"]["agent"]
        except HerdrError as e:
            if e.code in ("agent_not_found", "agent_not_running"):
                return None
            raise

    def agent_list(self) -> list[dict]:
        return self.call("agent", "list")["result"]["agents"]

    def pane_get(self, pane_id: str) -> dict | None:
        try:
            return self.call("pane", "get", pane_id)["result"]["pane"]
        except HerdrError as e:
            if e.code == "pane_not_found":
                return None
            raise

    def conversation_of(self, pane_id: str | None, info: dict | None = None) -> dict | None:
        """Native conversation of the agent running in a Herdr pane, when it can be identified.

        Prefers Herdr's own `agent_session` (reported for some agents). Herdr 0.9.5 reports none for
        Codex, so the fallback reads /proc (read-only): processes whose environment has
        HERDR_PANE_ID=<pane> and that hold a Codex rollout file open. Returns None when unavailable."""
        sess = (info or {}).get("agent_session")
        if isinstance(sess, dict) and sess.get("value"):
            return {"id": str(sess["value"]), "source": str(sess.get("source") or "herdr")}
        if not pane_id:
            return None
        needle = b"\0HERDR_PANE_ID=" + pane_id.encode() + b"\0"
        found: set[str] = set()
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/environ", "rb") as f:
                    env = b"\0" + f.read() + b"\0"
                if needle not in env:
                    continue
                for fd in os.listdir(f"/proc/{pid}/fd"):
                    m = ROLLOUT_RE.search(os.readlink(f"/proc/{pid}/fd/{fd}"))
                    if m:
                        found.add(m.group(1))
            except OSError:
                continue
        if not found:
            return None
        if len(found) > 1:
            return {"id": None, "source": "codex-rollout", "ambiguous": sorted(found)}
        return {"id": found.pop(), "source": "codex-rollout"}

    def workspace_list(self) -> list[dict]:
        return self.call("workspace", "list")["result"]["workspaces"]

    def pane_list(self, workspace_id: str) -> list[dict]:
        return self.call("pane", "list", "--workspace", workspace_id)["result"]["panes"]

    def workspace_create(self, cwd: str, label: str, env: dict[str, str]) -> dict:
        args = ["workspace", "create", "--cwd", cwd, "--label", label, "--no-focus"]
        for k, v in env.items():
            args += ["--env", f"{k}={v}"]
        return self.call(*args)["result"]

    def agent_start(self, name: str, kind: str, pane_id: str, agent_args: tuple[str, ...], timeout_ms: int) -> dict:
        args = ["agent", "start", name, "--kind", kind, "--pane", pane_id, "--timeout", str(timeout_ms)]
        if agent_args:
            args += ["--", *agent_args]
        return self.call(*args, timeout=timeout_ms / 1000 + 15)["result"]

    def pane_close(self, pane_id: str) -> dict:
        """Close one explicitly identified terminal pane through the official API."""
        return self.call("pane", "close", pane_id)["result"]

    def agent_prompt(self, name: str, text: str) -> dict:
        return self.call("agent", "prompt", name, text)["result"]

    def agent_read_visible(self, name: str, *, timeout: float | None = None) -> str:
        return self.call("agent", "read", name, "--source", "visible", raw=True, timeout=timeout)

    def agent_read(self, name: str, lines: int = 200, *, timeout: float | None = None) -> str:
        deadline = time.monotonic() + timeout if timeout is not None else None
        try:
            return self.call("agent", "read", name, "--source", "recent-unwrapped", "--lines", str(lines), raw=True, timeout=timeout)
        except HerdrError as e:
            # Alternate-screen agents only expose history while idle; fall back to the viewport.
            if e.code != "agent_not_idle":
                raise
            remaining = deadline - time.monotonic() if deadline is not None else None
            if remaining is not None and remaining <= 0:
                raise HerdrTimeout("capture_budget", "Presupuesto de lectura agotado")
            return self.call("agent", "read", name, "--source", "visible", raw=True, timeout=remaining)
