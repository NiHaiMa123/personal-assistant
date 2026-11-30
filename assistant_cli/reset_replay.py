"""Replay annotated public reset posts against a separately maintained publisher list."""

import argparse
from contextlib import closing
from http.client import HTTPException
import json
from pathlib import Path
import re
import sqlite3
import time

from .knowledge_review import valid_label
from . import reset_sources


POST = re.compile(r"https://x\.com/([a-zA-Z0-9_]{1,15})/status/[0-9]{1,22}")
PRODUCTS = ("codex", "gemini", "antigravity")
STATEMENTS = ("context", "indirect", "announcement", "correction", "withdrawal")
EVENT_TYPES = ("unspecified", "global_reset", "banked_credit")


def _load(path):
    with path.open("rb") as stream:
        data = stream.read(131073)
    if len(data) > 131072:
        raise ValueError("file exceeds 128 KiB")
    return json.loads(data)


def _publisher(url):
    if isinstance(url, str):
        match = POST.fullmatch(url)
        if match:
            return match[1].lower()
        if reset_sources.GEMINI_RELEASE.fullmatch(url):
            return reset_sources.GEMINI_PUBLISHER
    return None


def _index(posts, registry):
    index = {}
    for post in posts:
        if not isinstance(post, dict) or set(post) - {"event_type", "original_sha256"} != {
            "url", "parent", "product", "cycle", "statement", "summary", "observed", "expires"
        }:
            raise ValueError("unexpected post fields")
        product, statement = post["product"], post["statement"]
        event_type = post.get("event_type", "unspecified")
        if (product not in PRODUCTS or statement not in STATEMENTS or event_type not in EVENT_TYPES
                or not valid_label(post["cycle"])
                or not valid_label(post["summary"]) or type(post["observed"]) is not int
                or type(post["expires"]) is not int or not 0 <= post["observed"] < post["expires"] < 2**63
                or not isinstance(post["url"], str)):
            raise ValueError("invalid post metadata")
        if event_type == "unspecified" and "event_type" in post:
            post = {k: v for k, v in post.items() if k != "event_type"}
        publisher = _publisher(post["url"])
        parent = post["parent"]
        if (not publisher or (publisher == reset_sources.GEMINI_PUBLISHER and product != "gemini")
                or (parent is not None and not _publisher(parent))):
            raise ValueError("expected a public post reference")
        if "original_sha256" in post and (not isinstance(post["original_sha256"], str)
                                         or not re.fullmatch("[0-9a-f]{64}", post["original_sha256"])):
            raise ValueError("invalid original digest")
        url = post["url"]
        if url in index and index[url][0] != post:
            raise ValueError("post reference reused with different metadata")
        roles = registry.get(product, {})
        if not isinstance(roles, dict):
            raise ValueError("invalid publisher registry")
        role = roles.get(publisher)
        if role is None and statement == "context":
            role = "context"
        index[url] = (post, role)
    return index


def _ancestors(post, index):
    seen = {post["url"]}
    while post["parent"] is not None:
        url = post["parent"]
        if url in seen or url not in index:
            return None
        parent, role = index[url]
        if (role not in ("publisher", "reporter", "context") or parent["product"] != post["product"]
                or parent["cycle"] != post["cycle"] or parent["observed"] > post["observed"]):
            return None
        seen.add(url)
        post = parent
    return seen


def replay(db, posts, registry, now=None, *, check_original=None, clock=time.time):
    """Append reviewed observations and re-evaluate the affected conversations."""
    if not isinstance(registry, dict) or not isinstance(posts, list) or len(posts) > 256:
        raise ValueError("invalid public replay input")
    index = _index(posts, registry)
    if check_original is not None:
        for url, (post, role) in index.items():
            if role not in ("publisher", "reporter", "context"):
                continue
            digest = post.get("original_sha256")
            if not digest:
                raise ValueError("verified intake requires a reviewed original digest")
            original = check_original(url)
            if digest != original["original_sha256"] or post["observed"] != original["published"]:
                raise ValueError("original text or publication time changed; review the annotation")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS reset_intake_mode (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), mode TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS reset_post (
            url TEXT PRIMARY KEY, product TEXT NOT NULL, cycle TEXT NOT NULL, metadata TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS reset_post_cycle ON reset_post(product,cycle);
        CREATE TABLE IF NOT EXISTS reset_preview (
            product TEXT, cycle TEXT, observed INTEGER NOT NULL, phase TEXT NOT NULL,
            summary TEXT, reference TEXT NOT NULL, PRIMARY KEY(product,cycle));
    """)
    changes = []
    gaps = 0
    db.execute("BEGIN IMMEDIATE")
    with db:
        if now is None:
            now = int(clock())
        mode = "offline" if check_original is None else "verified"
        prior_mode = db.execute("SELECT mode FROM reset_intake_mode WHERE singleton=1").fetchone()
        if prior_mode is None:
            # Existing ledgers predate verification of original documents.
            prior_mode = ("offline",) if db.execute("SELECT 1 FROM reset_post LIMIT 1").fetchone() else (mode,)
            db.execute("INSERT INTO reset_intake_mode VALUES(1,?)", prior_mode)
        if prior_mode[0] != mode:
            raise ValueError("use separate ledgers for offline and source-verified intake")
        affected = set()
        for url, (post, role) in index.items():
            if role not in ("publisher", "reporter", "context"):
                continue
            # Printable cycle labels cannot contain NUL. Keep old untyped keys
            # intact while giving explicitly different events distinct state.
            cycle_key = (post["event_type"] + "\0" if "event_type" in post else "") + post["cycle"]
            pair = (post["product"], cycle_key)
            encoded = json.dumps(post, sort_keys=True)
            old = db.execute("SELECT metadata FROM reset_post WHERE url=?", (url,)).fetchone()
            if old and old[0] != encoded:
                raise ValueError("post reference reused with different metadata")
            db.execute("INSERT OR IGNORE INTO reset_post VALUES(?,?,?,?)", (url, *pair, encoded))
            affected.add(pair)
        for product, cycle in sorted(affected):
            rows = db.execute("SELECT metadata FROM reset_post WHERE product=? AND cycle=?", (product, cycle))
            thread = _index((json.loads(row[0]) for row in rows), registry)
            change, missing = _resolve(db, product, cycle, thread, now)
            gaps += missing
            if change is not None:
                changes.append(change)
    return {"changes": changes, "context_gaps": gaps}


def _resolve(db, product, cycle, index, now):
    records = []
    gaps = 0
    for post, role in index.values():
        if role not in ("publisher", "reporter") or post["observed"] > now or post["statement"] == "context":
            continue
        ancestors = _ancestors(post, index)
        statement = post["statement"]
        if ancestors is None or (statement in ("correction", "withdrawal") and not any(
                index[url][0]["statement"] != "context" for url in ancestors - {post["url"]})):
            gaps += 1
            continue
        phase = "hint" if role == "reporter" or statement == "indirect" else {
            "announcement": "confirmed", "withdrawal": "withdrawn", "correction": "corrected"
        }[statement]
        records.append((phase, post, ancestors))
    if not records:
        return None, gaps
    rank = max((phase != "hint", p["observed"]) for phase, p, _ in records)
    latest = [(phase, p, ancestors) for phase, p, ancestors in records
              if (phase != "hint", p["observed"]) == rank]
    superseded = set().union(*(ancestors - {p["url"]} for _, p, ancestors in latest))
    tips = sorted((p["url"], phase, p) for phase, p, _ in latest if p["url"] not in superseded)
    if any(p["expires"] <= now for _, _, p in tips):
        return None, gaps
    url, phase, post = tips[0]
    summary = post["summary"]
    if len({(kind, p["summary"]) for _, kind, p in tips}) > 1:
        phase, summary = "conflict", None
    prior = db.execute("SELECT phase, summary FROM reset_preview WHERE product=? AND cycle=?",
                       (product, cycle)).fetchone()
    db.execute("INSERT OR REPLACE INTO reset_preview VALUES (?,?,?,?,?,?)",
               (product, cycle, post["observed"], phase, summary, url))
    if prior and tuple(prior) == (phase, summary):
        return None, gaps
    return {"product": product, "cycle": post["cycle"], "event_type": post.get("event_type", "unspecified"),
            "phase": phase, "summary": summary,
            "sources": [link for link, _, _ in tips]}, gaps


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-originals", action="store_true", help="recheck the reviewed text and publication time")
    for name in ("db", "posts", "registry"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        with closing(sqlite3.connect(args.db)) as db:
            result = replay(db, _load(args.posts), _load(args.registry),
                            check_original=reset_sources.inspect if args.verify_originals else None)
    except (OSError, ValueError, sqlite3.Error, HTTPException) as exc:
        parser.exit(2, f"public reset replay failed: {exc}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
