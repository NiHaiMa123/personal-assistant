"""Review a small, operator-checked caption packet for one public video part. No network I/O."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys
import time

from .backup import on_recovery_hold
from .knowledge_replay import finish_review, init, review_once
from .knowledge_review import valid_label


def review_packet(db, doc, *, clock=time.time, ticket=None, admission=None):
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
    if ticket is not None:
        if (not isinstance(ticket, dict) or set(ticket) != {"topic", "version", "token", "evidence_ids"}
                or (ticket["topic"], ticket["version"]) != (topic, version)
                or not isinstance(ticket["token"], str) or not re.fullmatch("[0-9a-f]{32}", ticket["token"])):
            raise ValueError("invalid caption claim")
    if rows and ticket is not None:
        result = finish_review(db, ticket, rows, clock=clock, admission=admission)
    elif rows:
        result = review_once(db, lambda *_: rows, clock=clock, pair=(topic, version))
    else:
        result = {"status": "needs_visual" if visual else "no_captions"}
    return result | {"visual_references": list(dict.fromkeys(visual))}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--packet", type=Path)
    source.add_argument("--handoff-stdin", action="store_true", help="read a reviewed packet bound to its original claim")
    args = parser.parse_args(argv)
    try:
        ticket = None
        if args.handoff_stdin:
            data = sys.stdin.buffer.read(65537)
            if len(data) > 65536:
                raise ValueError("handoff too large")
            envelope = json.loads(data)
            if not isinstance(envelope, dict) or set(envelope) != {"ticket", "packet"}:
                raise ValueError("invalid caption handoff")
            ticket, packet = envelope["ticket"], envelope["packet"]
            if ticket is None:
                raise ValueError("missing claim")
        else:
            with args.packet.open("rb") as stream:
                data = stream.read(8193)
            if len(data) > 8192:
                raise ValueError("packet too large")
            packet = json.loads(data)
        with closing(sqlite3.connect(args.db, timeout=10)) as db:
            init(db)
            result = review_packet(db, packet, ticket=ticket)
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(2, "invalid caption input or unavailable queue\n")
    print(json.dumps(result, ensure_ascii=False))
    return int(result["status"] == "lost_claim")


if __name__ == "__main__":
    raise SystemExit(main())
