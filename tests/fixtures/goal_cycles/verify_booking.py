"""Approved reference test. The candidate supplies the SQL schema."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier


def observe(database):
    with sqlite3.connect(database) as setup:
        setup.executescript(Path("booking.sql").read_text())
    barrier = Barrier(2)

    def reserve():
        with sqlite3.connect(database) as conn:
            barrier.wait(timeout=5)
            try:
                conn.execute("INSERT INTO reservations VALUES ('09:00', 1)")
            except sqlite3.IntegrityError:
                return False
            return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        contenders = [pool.submit(reserve) for _ in range(2)]
        confirmed = [future.result() for future in contenders]
    with sqlite3.connect(database) as conn:
        alone = conn.execute("SELECT COUNT(*) FROM reservations WHERE active=1").fetchone()[0] == 1
        conn.execute("UPDATE reservations SET active=0 WHERE slot='09:00'")
        try:
            conn.execute("INSERT INTO reservations VALUES ('09:00', 1)")
            released = conn.execute("SELECT COUNT(*) FROM reservations WHERE active=1").fetchone()[0] == 1
        except sqlite3.IntegrityError:
            released = False
    return {"solo_una_confirmacion": alone and sum(confirmed) == 1, "cancelar_libera_hueco": released}


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        print(json.dumps(observe(Path(tmp) / "booking.sqlite")))
