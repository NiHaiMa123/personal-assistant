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


def _lookup_thread(thread, roots):
    """Resolve the handle of a parent only from its independently checked post."""
    by_id = {url.rsplit("/", 1)[1]: url for url in thread}
    missing = set()
    resolved = {}
    for url, (post, role) in thread.items():
        if post["parent"]:
            parent_id = post["parent"].rsplit("/", 1)[1]
            parent = by_id.get(parent_id)
            if parent:
                if roots[parent] != roots[url]:
                    raise ValueError("linked originals disagree on the conversation root")
                post = post | {"parent": parent}
            else:
                missing.add(parent_id)
        resolved[url] = (post, role)
    return resolved, missing


def _load_thread(db, product, cycle, registry, strict):
    rows = db.execute("SELECT metadata FROM reset_post WHERE product=? AND cycle=?", (product, cycle))
    thread = _index((json.loads(row[0]) for row in rows), registry)
    if strict:
        roots = dict(db.execute("""SELECT x.url,x.root_id FROM reset_x_thread x
            JOIN reset_post p ON p.url=x.url WHERE p.product=? AND p.cycle=?""", (product, cycle)))
        return _lookup_thread(thread, roots)
    return thread, set()


def replay(db, posts, registry, now=None, *, check_original=None, lookup=None, clock=time.time):
    """Append reviewed observations and re-evaluate the affected conversations."""
    if not isinstance(registry, dict) or not isinstance(posts, list) or len(posts) > 256:
        raise ValueError("invalid public replay input")
    index = _index(posts, registry)
    if lookup is not None and check_original is not None:
        raise ValueError("choose one source verification mode")
    roots = {}
    inspect = lookup.inspect if lookup is not None else check_original
    if inspect is not None:
        for url, (post, role) in index.items():
            if role not in ("publisher", "reporter", "context"):
                continue
            digest = post.get("original_sha256")
            if not digest:
                raise ValueError("verified intake requires a reviewed original digest")
            original = inspect(url)
            if digest != original["original_sha256"] or post["observed"] != original["published"]:
                raise ValueError("original text or publication time changed; review the annotation")
            if lookup is not None:
                parent = post["parent"]
                match = reset_sources.X_POST.fullmatch(parent) if parent is not None else None
                if ((parent is not None and match is None)
                        or (match[2] if match else None) != original["parent_id"]):
                    raise ValueError("annotation does not identify the direct reply parent")
                roots[url] = original["conversation_id"]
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
    missing_parents = set()
    db.execute("BEGIN IMMEDIATE")
    with db:
        if now is None:
            now = int(clock())
        mode = "x_lookup" if lookup is not None else ("offline" if check_original is None else "verified")
        prior_mode = db.execute("SELECT mode FROM reset_intake_mode WHERE singleton=1").fetchone()
        if prior_mode is None:
            # Existing ledgers predate verification of original documents.
            prior_mode = ("offline",) if db.execute("SELECT 1 FROM reset_post LIMIT 1").fetchone() else (mode,)
            db.execute("INSERT INTO reset_intake_mode VALUES(1,?)", prior_mode)
        if prior_mode[0] != mode:
            raise ValueError("use separate ledgers for offline and source-verified intake")
        if lookup is not None:
            db.execute("""CREATE TABLE IF NOT EXISTS reset_x_thread(
                post_id TEXT PRIMARY KEY, url TEXT NOT NULL UNIQUE, root_id TEXT NOT NULL)""")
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
            if lookup is not None:
                post_id = url.rsplit("/", 1)[1]
                previous = db.execute("SELECT url,root_id FROM reset_x_thread WHERE post_id=?", (post_id,)).fetchone()
                if previous and tuple(previous) != (url, roots[url]):
                    raise ValueError("post ID has conflicting author or thread metadata")
                db.execute("INSERT OR IGNORE INTO reset_x_thread VALUES(?,?,?)", (post_id, url, roots[url]))
            db.execute("INSERT OR IGNORE INTO reset_post VALUES(?,?,?,?)", (url, *pair, encoded))
            affected.add(pair)
        for product, cycle in sorted(affected):
            thread, missing = _load_thread(db, product, cycle, registry, lookup is not None)
            missing_parents.update(missing)
            change, count = _current(product, thread, now, strict=lookup is not None)
            gaps += count
            if change and _record_change(db, product, cycle, change, thread):
                changes.append(change)
    result = {"changes": changes, "context_gaps": gaps}
    if lookup is not None:
        result["missing_parent_ids"] = sorted(missing_parents)
    return result


def _current(product, index, now, *, strict):
    records = []
    gaps = 0
    unresolved_corrections = []
    for post, role in index.values():
        if role not in ("publisher", "reporter") or post["observed"] > now or post["statement"] == "context":
            continue
        ancestors = _ancestors(post, index)
        statement = post["statement"]
        if ancestors is None or (statement in ("correction", "withdrawal") and not any(
                index[url][0]["statement"] != "context" for url in ancestors - {post["url"]})):
            gaps += 1
            if strict and role == "publisher" and statement in ("correction", "withdrawal"):
                unresolved_corrections.append(post["observed"])
            continue
        phase = "hint" if role == "reporter" or statement == "indirect" else {
            "announcement": "confirmed", "withdrawal": "withdrawn", "correction": "corrected"
        }[statement]
        records.append((phase, post, ancestors))
    if not records:
        return None, gaps
    rank = max((phase != "hint", p["observed"]) for phase, p, _ in records)
    if unresolved_corrections and (not rank[0] or max(unresolved_corrections) >= rank[1]):
        return None, gaps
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
    result = {"product": product, "cycle": post["cycle"], "event_type": post.get("event_type", "unspecified"),
              "phase": phase, "summary": summary, "sources": [link for link, _, _ in tips]}
    if strict:
        chains = []
        for source in result["sources"]:
            chain = [source]
            while index[chain[-1]][0]["parent"]:
                chain.append(index[chain[-1]][0]["parent"])
            chains.append(chain)
        result["threads"] = chains
    return result, gaps


def _record_change(db, product, cycle, result, index):
    phase, summary = result["phase"], result["summary"]
    url = result["sources"][0]
    prior = db.execute("SELECT phase, summary FROM reset_preview WHERE product=? AND cycle=?",
                       (product, cycle)).fetchone()
    db.execute("INSERT OR REPLACE INTO reset_preview VALUES (?,?,?,?,?,?)",
               (product, cycle, index[url][0]["observed"], phase, summary, url))
    return not prior or tuple(prior) != (phase, summary)


def show(db, product, cycle, event_type, registry, *, clock=time.time):
    if product not in PRODUCTS or not valid_label(cycle) or not isinstance(registry, dict):
        raise ValueError("invalid product, cycle or registry")
    key = cycle if event_type == "unspecified" else event_type + "\0" + cycle
    db.execute("BEGIN")
    with db:
        row = db.execute("SELECT mode FROM reset_intake_mode WHERE singleton=1").fetchone()
        if not row:
            raise ValueError("ledger has no completed intake")
        mode = row[0]
        thread, missing = _load_thread(db, product, key, registry, mode == "x_lookup")
        current, gaps = _current(product, thread, int(clock()), strict=mode == "x_lookup")
        return {"mode": mode, "current": current, "context_gaps": gaps, "missing_parent_ids": sorted(missing)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    verification = parser.add_mutually_exclusive_group()
    verification.add_argument("--verify-originals", action="store_true", help="recheck the reviewed text and publication time")
    verification.add_argument("--x-lookup", type=Path, help="check originals and direct reply IDs against a local X v2 lookup export")
    for name in ("db", "registry"):
        parser.add_argument("--" + name, required=True, type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--posts", type=Path)
    action.add_argument("--show", nargs=2, metavar=("PRODUCT", "CYCLE"), help="read the currently valid conclusion")
    parser.add_argument("--event-type", choices=EVENT_TYPES, help="event subtype for --show")
    args = parser.parse_args(argv)
    try:
        if args.show:
            if args.verify_originals or args.x_lookup:
                parser.error("--show reads the local ledger")
            with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                result = show(db, *args.show, args.event_type or "unspecified", _load(args.registry))
        else:
            if args.event_type:
                parser.error("--event-type applies to --show")
            with closing(sqlite3.connect(args.db)) as db:
                result = replay(db, _load(args.posts), _load(args.registry),
                                check_original=reset_sources.inspect if args.verify_originals else None,
                                lookup=reset_sources.LookupExport(args.x_lookup) if args.x_lookup else None)
    except (OSError, ValueError, sqlite3.Error, HTTPException) as exc:
        parser.exit(2, f"public reset replay failed: {exc}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
