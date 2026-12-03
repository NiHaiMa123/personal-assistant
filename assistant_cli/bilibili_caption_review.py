"""Bind a reviewed conclusion to an unchanged public Bilibili subtitle excerpt."""

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import time

from . import bilibili_caption_queue, bilibili_subtitles, caption_review, knowledge_queue
from .media_captions import VISUAL_CUE
from .knowledge_review import valid_label


def evidence(bvid, part, *, collect=bilibili_subtitles.collect):
    if not bilibili_subtitles.valid_input(bvid, part):
        raise ValueError("expected one public BV and one part")
    result = collect(bvid, part)
    if result.get("status") != "ok":
        return {"status": result.get("status", "unavailable"), "cues": []}
    published = result.get("published")
    if type(published) is not int or published <= 0:
        return {"status": "no_publication_time", "cues": []}
    cues = []
    for row in result["excerpts"][:8]:
        second, text = row["second"], row["text"]
        if type(second) is not int or not 0 <= second < 86400 or not valid_label(text):
            continue
        raw = json.dumps([bvid, part, published, second, text], ensure_ascii=False, separators=(",", ":"))
        cues.append({"second": second, "excerpt": text, "needs_visual": bool(VISUAL_CUE.search(text)),
                     "excerpt_sha256": hashlib.sha256(raw.encode()).hexdigest()})
    return {"status": "ok", "bvid": bvid, "part": part, "published": published,
            "source_url": bilibili_subtitles.public_video_url(bvid, part), "cues": cues}


def review(db, doc, *, preview=evidence, clock=None):
    if clock is None:
        clock = time.time
    if not isinstance(doc, dict) or set(doc) != {"ticket", "bvid", "part", "reviewed"}:
        raise ValueError("invalid review envelope")
    if not bilibili_subtitles.valid_input(doc["bvid"], doc["part"]):
        raise ValueError("expected one public BV and one part")
    ticket = doc["ticket"]
    chosen = doc["reviewed"]
    if (not isinstance(ticket, dict) or set(ticket) != {"topic", "version", "token", "evidence_ids"}
            or not valid_label(ticket["topic"]) or not valid_label(ticket["version"])
            or not isinstance(ticket["token"], str) or not re.fullmatch("[0-9a-f]{32}", ticket["token"])
            or not isinstance(ticket["evidence_ids"], list) or not 1 <= len(ticket["evidence_ids"]) <= 256
            or not all(isinstance(eid, str) and 0 < len(eid) <= 128 for eid in ticket["evidence_ids"])):
        raise ValueError("expected a current, scoped claim")
    if not isinstance(chosen, list) or not 1 <= len(chosen) <= 8:
        raise ValueError("expected one to eight reviewed cues")
    seen = set()
    for item in chosen:
        if (not isinstance(item, dict) or set(item) != {"second", "excerpt_sha256", "reviewed_summary"}
                or type(item["second"]) is not int or not 0 <= item["second"] < 86400
                or not isinstance(item["excerpt_sha256"], str) or not re.fullmatch("[a-f0-9]{64}", item["excerpt_sha256"])
                or not valid_label(item["reviewed_summary"]) or item["second"] in seen):
            raise ValueError("invalid or duplicate reviewed cue")
        seen.add(item["second"])
    # No network or source processing before validation, and no DB write if the source changed.
    if caption_review.on_recovery_hold(db):
        return {"status": "recovery_hold"}
    # A replay or wrong batch is not allowed to fetch another public part.
    # The transaction in finish_review still verifies the claim after I/O.
    job = knowledge_queue.active_claim(db, ticket["token"], ticket["evidence_ids"], int(clock()))
    if job is None or tuple(job[1:]) != (ticket["topic"], ticket["version"]):
        return {"status": "lost_claim"}
    def approve_at(now):
        return bilibili_caption_queue.ticket_binding(db, ticket, doc["bvid"], doc["part"], now=now)
    approval = approve_at(int(clock()))
    if approval in ("invalid", "expired"):
        return {"status": "approval_expired" if approval == "expired" else "caption_not_approved"}
    if approval == "approved" and len(chosen) != 1:
        raise ValueError("one reviewed assertion per approval")
    fresh = preview(doc["bvid"], doc["part"])
    if fresh["status"] != "ok":
        return {"status": "source_not_verified", "reason": fresh["status"]}
    excerpts = []
    for item in chosen:
        hits = [cue for cue in fresh["cues"] if cue["second"] == item["second"]]
        if (len(hits) != 1 or hits[0]["needs_visual"]
                or hits[0]["excerpt_sha256"] != item["excerpt_sha256"]):
            return {"status": "stale_or_visual_cue"}
        excerpts.append({"second": item["second"], "needs_visual": False,
                         "reviewed_summary": item["reviewed_summary"]})
    return caption_review.review_packet(db, {"topic": ticket["topic"], "version": ticket["version"],
                                           "bvid": fresh["bvid"], "part": fresh["part"],
                                           "published": fresh["published"], "excerpts": excerpts}, ticket=ticket,
                                        clock=clock, admission=approve_at)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    view = actions.add_parser("preview")
    view.add_argument("bvid")
    view.add_argument("part", type=int)
    apply = actions.add_parser("review")
    apply.add_argument("--db", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "preview":
            result = evidence(args.bvid, args.part)
        else:
            raw = sys.stdin.buffer.read(32769)
            if len(raw) > 32768:
                raise ValueError("review envelope exceeds size limit")
            doc = json.loads(raw)
            target = args.db.resolve(strict=True)
            if args.db.is_symlink() or not target.is_file():
                raise ValueError("review requires an existing knowledge database")
            with closing(sqlite3.connect(target.as_uri()+"?mode=rw", uri=True, timeout=5)) as db:
                result = review(db, doc)
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(2, "invalid caption review or unavailable knowledge state\n")
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in ("ok", "community_only", "confirmed", "conflict") else 2


if __name__ == "__main__":
    raise SystemExit(main())
