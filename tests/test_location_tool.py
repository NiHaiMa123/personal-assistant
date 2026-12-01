from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import uuid4

from assistant_cli import location_share
from assistant_cli.location_tool import current, reply


class LocationToolTests(unittest.TestCase):
    def test_query_reads_current_and_hides_expired_or_cleared_location(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"location.sqlite3"
            db = sqlite3.connect(path)
            location_share.init(db)
            point = {"id": str(uuid4()), "latitude": 31.23456, "longitude": 121.98765, "observed": 1000}
            self.assertEqual(location_share.share(db, point, ttl=600, now=1000), "shared")
            db.close()
            result = current(path, 1001)
            self.assertEqual((result["latitude"], result["longitude"]), (31.23, 121.99))
            self.assertIn("有效期", reply(path, 1001))
            self.assertEqual(current(path, 1601)["status"], "no_current_share")
            db = sqlite3.connect(path)
            location_share.init(db)
            self.assertEqual(location_share.inspect(db, now=1002, clear=True, through=1002)["status"], "cleared")
            db.close()
            self.assertEqual(current(path, 1003)["status"], "no_current_share")
            self.assertIn("没有仍有效", reply(path, 1003))

    def test_missing_store_is_not_a_location(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(current(Path(folder)/"missing", 1)["status"], "no_current_share")


if __name__ == "__main__":
    unittest.main()
