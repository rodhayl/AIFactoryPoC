"""Exercise the real HTTP entry point, including two concurrent clients."""
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app import make_server


class BookingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.database = str(Path(self.temp.name) / "test.sqlite3")
        self.server = make_server(self.database, 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def request(self, method="GET", path="/api/reservations?day=2030-01-02", data=None):
        body = None if data is None else json.dumps(data).encode()
        request = Request(self.url + path, data=body, method=method,
                          headers={"Content-Type": "application/json"})
        try:
            response = urlopen(request, timeout=10)
        except HTTPError as error:
            response = error
        with response:
            content = response.read()
            return response.status, json.loads(content) if content else None

    def book(self, person="Ana", start="09:00", day="2030-01-02"):
        return self.request("POST", "/api/reservations", {"day": day, "start": start, "person": person})

    def test_two_simultaneous_requests_have_exactly_one_winner(self):
        barrier = threading.Barrier(2)
        def attempt(person):
            barrier.wait(timeout=5)
            return self.book(person)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, ("Ana", "Luis")))
        self.assertEqual(sorted(status for status, _ in results), [201, 409])
        self.assertEqual(len(self.request()[1]["reservations"]), 1)
        with sqlite3.connect(self.database) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reservations WHERE status='active'").fetchone()[0], 1)

    def test_cancellation_releases_slot_and_preserves_history(self):
        status, original = self.book()
        self.assertEqual(status, 201)
        self.assertEqual(self.request("DELETE", "/api/reservations/" + original["id"])[0], 204)
        self.assertEqual(self.request()[1]["reservations"], [])
        status, new = self.book("Luis")
        self.assertEqual(status, 201)
        self.assertNotEqual(new["id"], original["id"])
        with sqlite3.connect(self.database) as db:
            self.assertEqual(db.execute("SELECT status FROM reservations WHERE id=?", (original["id"],)).fetchone()[0], "cancelled")
        self.assertEqual(self.request("DELETE", "/api/reservations/" + original["id"])[0], 404)
        self.assertEqual(len(self.request()[1]["reservations"]), 1)

    def test_other_slots_and_days_are_independent(self):
        self.assertEqual(self.book()[0], 201)
        self.assertEqual(self.book("Luis", "10:00")[0], 201)
        self.assertEqual(self.book("Luis", "09:00", "2030-01-03")[0], 201)
        self.assertEqual(len(self.request()[1]["reservations"]), 2)

    def test_invalid_input_never_reserves(self):
        for payload in ({"day": "invalid", "start": "09:00", "person": "Ana"},
                        {"day": "2030-01-02", "start": "09:30", "person": "Ana"},
                        {"day": "2030-01-02", "start": "09:00", "person": " "},
                        [], {"day": "2030-01-02", "start": "09:00", "person": "x" * 61}):
            self.assertEqual(self.request("POST", "/api/reservations", payload)[0], 400)
        self.assertEqual(self.request()[1]["reservations"], [])

    def test_database_survives_server_restart(self):
        status, original = self.book()
        self.assertEqual(status, 201)
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.server = make_server(self.database, 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.assertEqual(self.request()[1]["reservations"][0]["id"], original["id"])
        self.assertEqual(self.book("Luis")[0], 409)

    def test_calendar_is_served_locally(self):
        with urlopen(self.url + "/", timeout=10) as response:
            self.assertEqual(response.status, 200)
            html = response.read().decode()
        self.assertIn('id="race"', html)
        self.assertIn("Promise.all", html)
        self.assertIn('id="reservations"', html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
