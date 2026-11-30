"""Inspect an exported SRT locally and hand off only separately reviewed summaries."""
import argparse
import json
from pathlib import Path
import re

from .knowledge_review import valid_label
from .media_captions import MAX_SUBTITLES, candidates


def inspect(srt, bvid, part, term):
    if (not re.fullmatch(r"BV[A-Za-z0-9]{10}", bvid) or not 1 <= part <= 1000
            or not term.strip() or not term.isprintable() or len(term) > 64):
        raise ValueError("invalid caption selection")
    return candidates(srt, bvid, part, term)


def handoff(selection, ticket, bvid, part, published, summaries):
    if not isinstance(ticket, dict) or not {"token", "topic", "version", "evidence_ids"} <= ticket.keys():
        raise ValueError("a current queue claim is required")
    by_time = {}
    for row in selection["candidates"]:
        by_time.setdefault(row["second"], []).append(row)
    excerpts = []
    seen = set()
    for stamp, summary in summaries:
        second = int(stamp)
        matches = by_time.get(second, [])
        if (second in seen or len(matches) != 1 or matches[0]["needs_visual"]
                or not valid_label(summary)):
            raise ValueError("summary must refer to one unambiguous subtitle hit")
        seen.add(second)
        excerpts.append({"second": second, "reviewed_summary": summary, "needs_visual": False})
    for second, group in by_time.items():
        if any(row["needs_visual"] for row in group):
            excerpts.append({"second": second, "reviewed_summary": None, "needs_visual": True})
    claim = {key: ticket[key] for key in ("topic", "version", "token", "evidence_ids")}
    packet = dict(topic=claim["topic"], version=claim["version"], bvid=bvid, part=part,
                  published=published, excerpts=excerpts)
    return {"ticket": claim, "packet": packet}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("srt", type=Path)
    parser.add_argument("bvid")
    parser.add_argument("part", type=int)
    parser.add_argument("term")
    parser.add_argument("--ticket", type=Path, help="JSON from knowledge_queue claim --pair TOPIC VERSION")
    parser.add_argument("--published", type=int, help="original video publication time in Unix seconds")
    parser.add_argument("--summary", action="append", nargs=2, metavar=("SECOND", "CHECKED_TEXT"), default=[])
    args = parser.parse_args(argv)
    try:
        with args.srt.open("rb") as stream:
            raw = stream.read(MAX_SUBTITLES + 1)
        if len(raw) > MAX_SUBTITLES:
            raise ValueError("subtitle exceeds size limit")
        result = inspect(raw.decode("utf-8-sig"), args.bvid, args.part, args.term)
        if args.ticket:
            if args.published is None:
                raise ValueError("original publication time required")
            with args.ticket.open("rb") as stream:
                claim = stream.read(65537)
            if len(claim) > 65536:
                raise ValueError("claim too large")
            result = handoff(result, json.loads(claim), args.bvid, args.part, args.published, args.summary)
        elif args.summary or args.published is not None:
            raise ValueError("reviewed summaries require a queue claim")
        # ASCII JSON also travels unchanged through Windows shell text pipes.
        print(json.dumps(result, ensure_ascii=bool(args.ticket)))
    except (OSError, UnicodeError, ValueError) as exc:
        parser.exit(2, f"caption handoff failed: {exc}\n")


if __name__ == "__main__":
    main()
