"""Review a small, operator-checked caption packet for one public video part. No network I/O."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import time

from .backup import on_recovery_hold
from .knowledge_replay import init, review_once
from .knowledge_review import valid_label


def review_packet(db, doc, *, clock=time.time):
    if on_recovery_hold(db):
        return {"status": "recovery_hold"}
    if not isinstance(doc, dict) or set(doc) != {"topic", "version", "bvid", "part", "published", "excerpts"}:
        raise ValueError("invalid caption packet fields")
    topic, version = doc["topic"], doc["version"]
    bvid, part, published = doc["bvid"], doc["part"], doc["published"]
    if (not all(map(valid_label, (topic, version))) or not isinstance(bvid, str)
            or not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid) or type(part) is not int or not 1 <= part <= 1000
            or type(published) is not int or not 0 <= published <= clock()):
        raise ValueError("expected one public video, one part and a valid version and date")
    excerpts = doc["excerpts"]
    if not isinstance(excerpts, list) or len(excerpts) > 8:
        raise ValueError("expected at most eight reviewed excerpts")
    rows, visual = [], []
    for item in excerpts:
        if not isinstance(item, dict) or set(item) != {"second", "needs_visual", "reviewed_summary"}:
            raise ValueError("invalid excerpt")
        sec = item["second"]
        summary = item["reviewed_summary"]
        if type(sec) is not int or not 0 <= sec < 86400 or type(item["needs_visual"]) is not bool:
            raise ValueError("invalid excerpt timestamp or visual flag")
        url = f"https://www.bilibili.com/video/{bvid}/?p={part}&t={sec}"
        if item["needs_visual"]:
            if summary is not None:
                raise ValueError("visual-only evidence must not supply a finding")
            visual.append(url)
        else:
            if not valid_label(summary):
                raise ValueError("expected a checked short finding")
            rows.append(dict(topic=topic, version=version, kind="community", published=published,
                             url=url, finding=summary))
    if rows:
        result = review_once(db, lambda *_: rows, clock=clock, pair=(topic, version))
    else:
        result = {"status": "needs_visual" if visual else "no_captions"}
    return result | {"visual_references": list(dict.fromkeys(visual))}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--packet", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        with args.packet.open("rb") as stream:
            data = stream.read(8193)
        if len(data) > 8192:
            raise ValueError("packet too large")
        with closing(sqlite3.connect(args.db, timeout=10)) as db:
            init(db)
            result = review_packet(db, json.loads(data))
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(2, "invalid caption input or unavailable queue\n")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
