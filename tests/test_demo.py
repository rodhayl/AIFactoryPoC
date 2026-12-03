"""Black-box checks against a freshly assembled, isolated Python zipapp."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import sqlite3
import subprocess
import sys
import unittest
import urllib.request
import zipapp


class Demo(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.state = base / "state"
        archive = base / "factory.pyz"
        zipapp.create_archive(Path(__file__).resolve().parents[1] / "src", archive)
        self.cmd = [sys.executable, "-I", str(archive), "--state", str(self.state)]
        self.invoke("init")

    def invoke(self, *args, code=0):
        proc = subprocess.run([*self.cmd, *args], capture_output=True, timeout=8)
        self.assertEqual(proc.returncode, code, proc.stderr)
        return json.loads(proc.stdout) if code == 0 else None

    def test_run_restart_review(self):
        self.invoke("init", code=1)
        self.invoke("run", "draft", code=1)
        self.invoke("approve")
        self.invoke("accept", "draft", code=1)
        self.invoke("run", "decision", code=1)
        self.invoke("run", "draft", "--interrupt-after-receipt", code=75)
        pending = self.invoke("status")
        self.assertEqual((pending["dispatches"], pending["cards"][0]["phase"]), (1, "intent"))
        self.invoke("accept", "draft", code=1)
        recovered = self.invoke("run", "draft")
        card = recovered["cards"][0]
        self.assertEqual((card["receipt"]["summary"], card["accepted"], recovered["dispatches"]), ("3", 0, 1))
        self.invoke("run", "decision", code=1)
        self.invoke("accept", "draft")
        final = self.invoke("run", "decision")
        self.assertEqual(final["cards"][1]["receipt"]["summary"], "Umbral alcanzado")
        self.assertEqual(self.invoke("run", "decision"), final)
        self.assertEqual(self.invoke("accept", "decision")["dispatches"], 2)

    def test_concurrent_claim(self):
        self.invoke("approve")
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = list(pool.map(lambda _: subprocess.run([*self.cmd, "run", "draft"],
                             capture_output=True, timeout=8), range(4)))
        for job in jobs:
            if job.returncode:
                self.assertIn("Intención sin recibo", job.stderr.decode())
        self.assertEqual(self.invoke("run", "draft")["dispatches"], 1)

    def test_uncertain_without_receipt(self):
        self.invoke("approve")
        with sqlite3.connect(self.state / "run.db") as db:
            db.execute("UPDATE cards SET phase='intent' WHERE id='draft'")
        self.invoke("run", "draft", code=1)
        self.assertEqual(self.invoke("status")["dispatches"], 0)

    def test_mismatched_identity(self):
        self.invoke("approve")
        self.invoke("run", "draft", "--interrupt-after-receipt", code=75)
        with sqlite3.connect(self.state / "run.db") as db:
            db.execute("UPDATE journal SET executor='other'")
        self.invoke("run", "draft", code=1)
        self.invoke("accept", "draft", code=1)

    def test_changed_receipt(self):
        self.invoke("approve")
        self.invoke("run", "draft")
        with sqlite3.connect(self.state / "run.db") as db:
            db.execute("UPDATE journal SET items=replace(items,'3','4')")
        self.invoke("accept", "draft", code=1)

    def test_loopback_status(self):
        proc = subprocess.Popen([*self.cmd, "serve"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            url = proc.stdout.readline().strip()
            self.assertTrue(url.startswith("http://127.0.0.1:"), proc.stderr.read() if not url else url)
            client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with client.open(url, timeout=3) as response:
                self.assertEqual(json.load(response), self.invoke("status"))
        finally:
            proc.terminate()
            proc.communicate(timeout=5)
