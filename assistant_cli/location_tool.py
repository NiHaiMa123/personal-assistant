"""Read-only owner access to the currently shared phone location."""
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import time

from .public_brief import BEIJING

DEFAULT_DB = Path("/var/lib/pa-location/state/personal-assistant/location.sqlite3")


def current(path=DEFAULT_DB, now=None):
    now = int(time.time()) if now is None else int(now)
    path = Path(path)
    if not path.exists():
        return {"status": "no_current_share"}
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            row = db.execute("""SELECT latitude,longitude,observed,expires FROM shared_location
                WHERE slot=1 AND expires>?""", (now,)).fetchone()
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        return {"status": "unavailable"}
    if row is None:
        return {"status": "no_current_share"}
    lat, lon, observed, expires = row
    return {"status": "last_shared", "latitude": lat, "longitude": lon,
            "observed": observed, "expires": expires,
            "observed_beijing": datetime.fromtimestamp(observed, BEIJING).strftime("%Y-%m-%d %H:%M:%S"),
            "expires_beijing": datetime.fromtimestamp(expires, BEIJING).strftime("%Y-%m-%d %H:%M:%S")}


def reply(path=DEFAULT_DB, now=None):
    result = current(path, now)
    if result["status"] == "unavailable":
        return "位置服务暂时不可读。"
    if result["status"] != "last_shared":
        return "当前没有仍有效的手机位置。"
    return ("手机最后分享的位置约为 "
            f"{result['latitude']:.2f}, {result['longitude']:.2f}，观察时间北京时间 "
            f"{result['observed_beijing']}，有效期到 {result['expires_beijing']}。坐标在接收时只保留两位小数。")
