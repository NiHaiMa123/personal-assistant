"""Resolve one claimed batch against an explicitly supplied offline source catalog."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit

from . import knowledge_queue as queue
from .knowledge_review import review_category, valid_label
from .backup import on_recovery_hold


def init(db):
    queue.init(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS knowledge_source (
            topic TEXT NOT NULL, version TEXT NOT NULL, kind TEXT NOT NULL,
            published INTEGER NOT NULL, url TEXT NOT NULL, finding TEXT NOT NULL,
            PRIMARY KEY(topic, version, kind, published, url, finding)
        );
        CREATE TABLE IF NOT EXISTS knowledge_result (
            job_id INTEGER PRIMARY KEY REFERENCES knowledge_job(id),
            topic TEXT NOT NULL, version TEXT NOT NULL, status TEXT NOT NULL,
            finding TEXT, citations TEXT NOT NULL, change_preview INTEGER NOT NULL,
            category TEXT NOT NULL DEFAULT ""
        );
        CREATE INDEX IF NOT EXISTS knowledge_result_pair ON knowledge_result(topic, version, job_id);
        CREATE TABLE IF NOT EXISTS public_release_check (
            job_id INTEGER PRIMARY KEY REFERENCES knowledge_job(id),
            tag TEXT NOT NULL, url TEXT NOT NULL, published INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS public_plan_check (
            product TEXT PRIMARY KEY, checked_at INTEGER NOT NULL, status TEXT NOT NULL,
            finding TEXT, source TEXT NOT NULL, terms_digest TEXT
        );
        CREATE TABLE IF NOT EXISTS public_plan_reference (
            product TEXT NOT NULL REFERENCES public_plan_check(product), url TEXT NOT NULL,
            PRIMARY KEY(product,url)
        );
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(knowledge_result)")}
    if "category" not in columns:
        db.execute("ALTER TABLE knowledge_result ADD COLUMN category TEXT NOT NULL DEFAULT ''")
    pending_migration = db.execute("""SELECT count(*) FROM knowledge_result
        WHERE category='' AND status IN ('confirmed','community_only','conflict','missing_source')""").fetchone()[0]
    if pending_migration:
        for status, category in (
            ("confirmed", "confirmed_fact"), ("community_only", "community_clue"),
            ("conflict", "unverified_mechanism"), ("missing_source", "unverified_mechanism"),
        ):
            db.execute("UPDATE knowledge_result SET category=? WHERE category='' AND status=?", (category, status))
    if db.in_transaction:
        db.commit()


def read_catalog(path):
    with path.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("offline catalog exceeds 64 KiB")
    return _validated_rows(json.loads(raw))


def _validated_rows(rows):
    if not isinstance(rows, list) or len(rows) > 128:
        raise ValueError("expected at most 128 offline source records")
    for row in rows:
        if not isinstance(row, dict) or set(row) != {
            "topic", "version", "kind", "published", "url", "finding"
        }:
            raise ValueError("invalid offline source fields")
        if (not all(valid_label(row[k]) for k in ("topic", "version", "finding"))
                or row["kind"] not in ("official", "community")
                or type(row["published"]) is not int or not 0 <= row["published"] < 2**63):
            raise ValueError("invalid offline source metadata")
        url = row["url"]
        if not isinstance(url, str) or not url.isprintable() or len(url) > 512:
            raise ValueError("invalid source URL")
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username is not None:
            raise ValueError("expected a public HTTPS reference")
    return rows


def _resolve(db, topic, version, now):
    for kind in ("official", "community"):
        rows = db.execute("""
            SELECT finding, url, published FROM knowledge_source
            WHERE topic=? AND version=? AND kind=? AND published=(
                SELECT max(published) FROM knowledge_source
                WHERE topic=? AND version=? AND kind=? AND published<=?
            ) ORDER BY finding, url
        """, (topic, version, kind, topic, version, kind, now))
        first = rows.fetchone()
        if first is None:
            continue
        finding, url, published = first
        citations = [{"url": url, "published": published, "kind": kind}]
        for other, link, date in rows:
            if other != finding:
                citations[0]["finding"] = finding
                citations.append({"url": link, "published": date, "kind": kind, "finding": other})
                return "conflict", None, citations
        status = "confirmed" if kind == "official" else "community_only"
        return status, finding, citations
    return "missing_source", None, []


def review_once(db, lookup, *, clock=time.time, pair=None, resolve_checked=None):
    """Look up sources outside the lock; persist the result and finish together."""
    ticket = queue.claim(db, clock=clock, pair=pair, include_manual=False)
    if ticket is None:
        return {"status": "recovery_hold" if on_recovery_hold(db) else "idle"}
    topic, version = ticket["topic"], ticket["version"]
    return finish_review(db, ticket, lookup(topic, version), clock=clock, resolve_checked=resolve_checked)


def finish_review(db, ticket, rows, *, clock=time.time, resolve_checked=None, admission=None):
    """Resolve only the exact, still-leased batch supplied by the caller."""
    topic, version = ticket["topic"], ticket["version"]
    sources = _validated_rows(list(rows))
    db.execute("BEGIN IMMEDIATE")
    with db:
        now = int(clock())
        if admission is not None:
            state = admission(now)
            if state not in ("legacy", "approved"):
                return {"status": "approval_expired" if state == "expired" else "caption_not_approved"}
        job = queue._finish_job(db, ticket["token"], ticket["evidence_ids"], now)
        if job is None:
            return {"status": "lost_claim"}
        if tuple(job[1:]) != (topic, version):
            raise ValueError("claim belongs to a different topic or version")
        submitted = db.execute("""SELECT s.payload FROM knowledge_submitted_source s
            JOIN knowledge_evidence e USING(evidence_id) WHERE e.job_id=?""", (job[0],))
        sources.extend(_validated_rows([json.loads(r[0]) for r in submitted]))
        for row in sources:
            if (row["topic"], row["version"]) != (topic, version):
                raise ValueError("source belongs to a different topic or version")
            if row["published"] <= now:
                db.execute("""INSERT OR IGNORE INTO knowledge_source
                    (topic, version, kind, published, url, finding) VALUES (?, ?, ?, ?, ?, ?)""",
                    (topic, version, row["kind"], row["published"], row["url"], row["finding"]))
        if resolve_checked is None:
            status, finding, citations = _resolve(db, topic, version, now)
        else:
            status, finding, citations = resolve_checked(db, job[0], sources, now)
        previous = db.execute("""SELECT status, finding FROM knowledge_result
            WHERE topic=? AND version=? ORDER BY job_id DESC LIMIT 1""", (topic, version)).fetchone()
        change = previous is not None and tuple(previous) != (status, finding)
        category = review_category(status) or ""
        db.execute("""INSERT INTO knowledge_result
            (job_id, topic, version, status, finding, citations, change_preview, category)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (job[0], topic, version, status, finding, json.dumps(citations), change, category))
        return {"topic": topic, "version": version, "status": status, "finding": finding,
                "citations": citations, "change_preview": change, "assessment": category or None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--pair", nargs=2, metavar=("TOPIC", "VERSION"), help="claim only this topic and version")
    args = parser.parse_args(argv)
    try:
        rows = read_catalog(args.catalog)
        if args.pair and not any((r["topic"], r["version"]) == tuple(args.pair)
                                 and r["published"] <= time.time() for r in rows):
            print(json.dumps({"status": "missing_catalog_pair"}))
            return 2
        def lookup(topic, version):
            return (r for r in rows if (r["topic"], r["version"]) == (topic, version))
        with closing(sqlite3.connect(args.db, timeout=10)) as db:
            init(db)
            result = review_once(db, lookup, pair=args.pair)
    except (ValueError, OSError, sqlite3.Error) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False))
    return int(result["status"] == "lost_claim")


if __name__ == "__main__":
    raise SystemExit(main())
