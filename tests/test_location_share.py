from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from assistant_cli.location_share import init, inspect, share


class LocationShareTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "fixture.sqlite3"
        self.db = self.open()
        self.point = dict(id=str(uuid4()), latitude=0.12345, longitude=-0.45678, observed=100)

    def open(self):
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        init(db)
        return db

    def test_rounds_on_entry_and_replay_cannot_extend_or_revive_after_clear(self):
        self.assertEqual(share(self.db, self.point, ttl=20, now=101), "shared")
        self.assertEqual(inspect(self.db, 110), {"status": "last_shared", "latitude": 0.12,
            "longitude": -0.46, "observed": 100, "expires": 120})
        self.assertEqual(share(self.db, self.point, ttl=200, now=115), "already_handled")
        inspect(self.db, 116, clear=True)
        self.db.close()
        self.db = self.open()
        self.assertEqual(share(self.db, self.point, ttl=200, now=117), "already_handled")
        delayed = self.point | {"id": str(uuid4()), "observed": 113}
        self.assertEqual(share(self.db, delayed, ttl=200, now=117), "not_newer")
        self.assertEqual(inspect(self.db, 117)["status"], "no_current_share")

    def test_expiry_order_and_coordinate_bounds(self):
        share(self.db, self.point, ttl=20, now=100)
        older = self.point | {"id": str(uuid4()), "observed": 99}
        self.assertEqual(share(self.db, older, ttl=20, now=100), "not_newer")
        self.assertEqual(inspect(self.db, 120)["status"], "no_current_share")
        for bad in ({"observed": 200}, {"observed": 0}, {"latitude": 91}, {"longitude": float("nan")},
                    {"latitude": True}, {"account": "extra"}):
            with self.assertRaises(ValueError):
                share(self.db, self.point | bad, ttl=20, now=120)
