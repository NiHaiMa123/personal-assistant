"""Keep one explicitly shared, time-limited location in a local owner-only store."""

import argparse
from contextlib import closing
import hashlib
import json
import math
import sqlite3
import sys
import time
from uuid import UUID

from .__main__ import state_path


MAX_TTL = 86400


def init(db):
    db.executescript("""
        PRAGMA secure_delete=ON;
        CREATE TABLE IF NOT EXISTS shared_location (
            slot INTEGER PRIMARY KEY CHECK(slot=1), latitude REAL NOT NULL,
            longitude REAL NOT NULL, observed INTEGER NOT NULL, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS location_event (
            digest TEXT PRIMARY KEY, observed INTEGER NOT NULL, expires INTEGER NOT NULL);
    """)


def _purge(db, now):
    db.execute("DELETE FROM shared_location WHERE expires<=?", (now,))
    db.execute("DELETE FROM location_event WHERE expires<=?", (now,))


def share(db, point, *, ttl, now=None):
    if not isinstance(point, dict) or set(point) != {"id", "latitude", "longitude", "observed"}:
        raise ValueError("expected share ID, coordinates and observation time")
    uid = point["id"]
    if not isinstance(uid, str) or str(UUID(uid)) != uid:
        raise ValueError("expected a canonical UUID")
    lat, lon, observed = point["latitude"], point["longitude"], point["observed"]
    if any(type(n) not in (float, int) or not -limit <= n <= limit or not math.isfinite(n)
           for n, limit in ((lat, 90), (lon, 180))):
        raise ValueError("invalid coordinates")
    if type(ttl) is not int or not 1 <= ttl <= MAX_TTL or type(observed) is not int:
        raise ValueError("invalid retention or observation time")
    digest = hashlib.sha256(uid.encode("ascii")).hexdigest()
    db.execute("BEGIN IMMEDIATE")
    with db:
        if now is None:
            now = int(time.time())
        if not now - ttl < observed <= now:
            raise ValueError("location is expired or in the future")
        _purge(db, now)
        if db.execute("SELECT 1 FROM location_event WHERE digest=?", (digest,)).fetchone():
            return "already_handled"
        last = db.execute("SELECT max(observed) FROM location_event").fetchone()[0]
        db.execute("INSERT INTO location_event VALUES(?,?,?)", (digest, observed, observed + MAX_TTL))
        if last is not None and observed <= last:
            return "not_newer"
        db.execute("INSERT OR REPLACE INTO shared_location VALUES(1,?,?,?,?)",
                   (round(lat, 2), round(lon, 2), observed, observed + ttl))
        return "shared"


def inspect(db, now=None, *, clear=False, through=None):
    db.execute("BEGIN IMMEDIATE")
    with db:
        if now is None:
            now = int(time.time())
        _purge(db, now)
        if clear:
            cutoff = now if through is None else through
            if type(cutoff) is not int or not now - MAX_TTL < cutoff <= now:
                raise ValueError("clear request is expired or in the future")
            db.execute("DELETE FROM shared_location WHERE observed<=?", (cutoff,))
            db.execute("""INSERT INTO location_event VALUES('clear',?,?) ON CONFLICT(digest) DO UPDATE
                SET observed=excluded.observed, expires=excluded.expires
                WHERE observed<excluded.observed""", (cutoff, cutoff + MAX_TTL))
            if db.execute("SELECT 1 FROM shared_location").fetchone():
                return {"status": "newer_share_kept"}
            return {"status": "cleared"}
        row = db.execute("SELECT latitude,longitude,observed,expires FROM shared_location WHERE slot=1").fetchone()
        if row is None:
            return {"status": "no_current_share"}
        return {"status": "last_shared", "latitude": row[0], "longitude": row[1],
                "observed": row[2], "expires": row[3]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="action", required=True)
    put = cmd.add_parser("share", help="read one owner-supplied JSON point from stdin")
    put.add_argument("--ttl-seconds", type=int, required=True)
    cmd.add_parser("show")
    cmd.add_parser("clear")
    cmd.add_parser("receive", help="receive a single phone operation from authenticated SSH stdin")
    args = parser.parse_args(argv)
    path = state_path().with_name("location.sqlite3")
    if args.action == "show" and not path.exists():
        print(json.dumps({"status": "no_current_share"}))
        return 0
    try:
        # The directory is private; also use a private file mode on POSIX.
        if not path.exists():
            path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=10)) as db:
            init(db)
            if args.action in ("share", "receive"):
                data = sys.stdin.buffer.read(2049)
                if len(data) > 2048:
                    raise ValueError("share too large")
                request = json.loads(data)
                if args.action == "share":
                    result = {"status": share(db, request, ttl=args.ttl_seconds)}
                elif not isinstance(request, dict):
                    raise ValueError("expected a phone request")
                elif set(request) == {"clear_through"}:
                    if type(request["clear_through"]) is not int:
                        raise ValueError("expected a clear timestamp")
                    result = inspect(db, clear=True, through=request["clear_through"])
                else:
                    result = {"status": share(db, request, ttl=600)}
            else:
                result = inspect(db, clear=args.action == "clear")
    except (ValueError, OSError, sqlite3.Error):
        parser.exit(2, "location operation failed\n")
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
