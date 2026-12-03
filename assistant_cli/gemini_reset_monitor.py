"""Isolated Gemini/Antigravity reset monitor using bounded public source leads.

The curated archive supplies candidate detail pages only.  Original post text is
accepted only after publish.x.com oEmbed confirms the exact canonical URL and
author.  oEmbed does not establish reply parents; archive linkage is therefore
reported as unverified story linkage rather than direct reply ancestry.
"""

import argparse
from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sqlite3
import sys
import time

from . import reset_sources

HISTORY_HOST = "geminireset.com"
HISTORY_PATH = "/history/"
DETAIL_LIMIT = 8
HISTORY_BYTES = 256 * 1024
DETAIL_BYTES = 128 * 1024
MAX_POSTS_PER_DETAIL = 16
AUTHORS = {"_mohansolo": "official", "_anshulr": "official"}
ALERTABLE = {"hint", "planned", "confirmed", "corrected", "cancelled", "delayed"}


def _authors_public():
    return dict(AUTHORS)


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.details = []
        self.canonical = None
        self.scripts = []
        self._script = False
        self._parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a":
            href = attrs.get("href") or ""
            if re.fullmatch(r"/resets/[a-z0-9-]{3,80}/", href):
                self.details.append("https://" + HISTORY_HOST + href)
        elif tag == "link" and attrs.get("rel") == "canonical":
            self.canonical = attrs.get("href")
        elif tag == "script" and attrs.get("type") == "application/ld+json":
            self._script = True
            self._parts = []

    def handle_endtag(self, tag):
        if tag == "script" and self._script:
            self.scripts.append("".join(self._parts))
            self._script = False

    def handle_data(self, data):
        if self._script:
            self._parts.append(data)


def _parse_html(html, detail_url=None):
    parser = _Links()
    parser.feed(html)
    parser.close()
    if detail_url is not None and parser.canonical != detail_url:
        raise ValueError("detail canonical URL does not match the discovered lead")
    return parser


def discover_details(*, fetch=reset_sources.read, limit=DETAIL_LIMIT):
    html = fetch(HISTORY_HOST, HISTORY_PATH, "text/html", HISTORY_BYTES).decode("utf-8")
    parser = _parse_html(html)
    links = []
    for url in parser.details:
        if url not in links:
            links.append(url)
    if not links:
        raise ValueError("history feed has no detail leads")
    return links[:limit]


def _walk_graph(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_graph(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_graph(child)


def _stamp(value):
    if not isinstance(value, str):
        raise ValueError("posting is missing a publication timestamp")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("posting timestamp needs a timezone")
    return int(stamp.timestamp())


def _author(posting, url):
    match = reset_sources.X_POST.fullmatch(url)
    if not match:
        raise ValueError("archive lead is not a canonical public X post URL")
    author = posting.get("author")
    author_id = author.get("@id") if isinstance(author, dict) else None
    expected = "https://geminireset.com/#person-" + match[1].lower()
    if author_id != expected:
        raise ValueError("archive author attribution does not match the post URL")
    return match[1].lower()


def parse_detail(html, detail_url, *, authors=AUTHORS):
    parser = _parse_html(html, detail_url)
    postings = []
    for script in parser.scripts:
        try:
            document = json.loads(script)
        except ValueError:
            continue
        for node in _walk_graph(document):
            if node.get("@type") == "SocialMediaPosting" and isinstance(node.get("url"), str):
                postings.append(node)
    if not postings:
        raise ValueError("detail has no structured public posts")
    posts = []
    seen = set()
    for posting in postings[:MAX_POSTS_PER_DETAIL]:
        url = posting["url"]
        if url in seen:
            continue
        seen.add(url)
        author = _author(posting, url)
        role = "root" if posting.get("articleBody") is not None else "archive_reply"
        if role == "archive_reply" and author not in authors:
            continue
        if author not in authors:
            raise ValueError("detail root author is outside the explicit allowlist")
        posts.append({"url": url, "author": author, "archive_role": role,
                      "archive_published": _stamp(posting.get("datePublished"))})
    if not any(post["archive_role"] == "root" for post in posts):
        raise ValueError("detail has no allowlisted root post")
    normalized = html.replace("\n", " ")
    promised = re.findall(r'delivers\s+the\s+promise\s+posted\s+on\s*<a\s+href="(/resets/[a-z0-9-]{3,80}/)"', normalized, re.I)
    kept = re.findall(r'Promise\s+kept.*?<a\s+href="(/resets/[a-z0-9-]{3,80}/)"', normalized, re.I)
    links = ["https://" + HISTORY_HOST + path for path in promised + kept]
    return {"detail_url": detail_url, "posts": posts, "promise_links": sorted(set(links))}


def classify_text(text, *, archive_reply=False):
    if not isinstance(text, str) or not text.strip() or len(text.encode()) > 65536:
        raise ValueError("original text is missing or oversized")
    lower = " ".join(text.lower().replace("’", "'").split())
    reset_word = re.search(r"\breset(?:s|ting|ted)?\b", lower) is not None
    quota = "quota" in lower or "limit" in lower
    scoped = (("gemini" in lower and ("antigravity" in lower or re.search(r"\bagy\b", lower))) or
              ("antigravity" in lower and quota))
    broad = any(term in lower for term in ("all users", "everyone", "everybody"))
    individual = ((re.search(r"\byour\b.{0,30}\b(quota|reset)\b",lower) is not None) or "your reset" in lower) and not broad
    future = any(term in lower for term in ("will issue", "will happen", "will reset", "soon", "planned", "promise", "after it"))
    explicit_correction = any(term in lower for term in ("correction:", "correcting ", "typo", "i meant", "not a reset", "no reset", "not resetting", "withdraw"))
    hypothetical = any(term in lower for term in ("if we", "would reset", "could reset", "might reset", "hypothetical", "speculation"))
    automatic = "automatic" in lower
    quoted_speculation = (lower.startswith(('"', '“')) or lower.startswith('>')) and any(term in lower for term in ("might", "could", "speculat"))
    if individual or automatic or quoted_speculation:
        return {"classification": "out_of_scope", "reason": "individual, automatic or speculative quota scope"}
    if hypothetical:
        if not (reset_word and quota and scoped):
            return {"classification": "out_of_scope", "reason": "hypothetical wording outside Gemini/Antigravity quota scope"}
        return {"classification": "hint", "reason": "hypothetical or speculative wording, not confirmation"}

    if explicit_correction and (scoped or reset_word):
        if any(term in lower for term in ("cancelled", "canceled", "not happening", "no reset")):
            return {"classification": "cancelled", "reason": "explicit cancellation with standing reset scope"}
        return {"classification": "correction", "reason": "explicit correction with standing reset scope"}
    clauses = re.split(r"[.!?\n;]+", lower)
    confirmed_clause = any(re.search(r"\breset(?:s|ting|ted)?\b", c) and "quota" in c and
                           (("gemini" in c and ("antigravity" in c or re.search(r"\bagy\b", c))) or "antigravity" in c) and
                           any(term in c for term in ("all users", "everyone", "everybody")) for c in clauses)
    if confirmed_clause and not future:
        return {"classification": "confirmed", "reason": "self-contained broad Gemini/Antigravity quota reset confirmation"}

    if future and (reset_word or (archive_reply and "happen" in lower)) and (scoped or archive_reply):
        if "delay" in lower or "taking" in lower or "takes some time" in lower:
            return {"classification": "delayed", "reason": "explicit delay, not completion"}
        return {"classification": "planned", "reason": "future promise or reaffirmation, not completion"}
    reset_scope_clause = any(re.search(r"\breset(?:s|ting|ted)?\b", c) and "quota" in c and
                             (("gemini" in c and ("antigravity" in c or re.search(r"\bagy\b", c))) or "antigravity" in c) for c in clauses)
    if reset_scope_clause:
        return {"classification": "hint", "reason": "in-scope but not a broad confirmation"}

    if archive_reply and any(term in lower for term in ("happen", "soon", "working")):
        return {"classification": "hint", "reason": "reply depends on unverified archive context"}
    return {"classification": "out_of_scope", "reason": "not a narrow Gemini/Antigravity reset statement"}


def _story_id(detail_url):
    return detail_url.rstrip("/").rsplit("/", 1)[1]


def _union(groups, a, b):
    root_a, root_b = _find(groups, a), _find(groups, b)
    if root_a != root_b:
        groups[root_b] = root_a


def _find(groups, item):
    groups.setdefault(item, item)
    while groups[item] != item:
        groups[item] = groups[groups[item]]
        item = groups[item]
    return item


def init_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS gemini_monitor_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS gemini_monitor_post(
            url TEXT PRIMARY KEY, story_key TEXT NOT NULL, detail_url TEXT NOT NULL,
            author TEXT NOT NULL, published INTEGER NOT NULL, text_sha256 TEXT NOT NULL,
            classification TEXT NOT NULL, reason TEXT NOT NULL, summary TEXT NOT NULL,
            archive_role TEXT NOT NULL, first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS gemini_monitor_story(
            story_key TEXT PRIMARY KEY, assessment TEXT NOT NULL, summary TEXT NOT NULL,
            source_url TEXT NOT NULL, detail_url TEXT NOT NULL, linkage TEXT NOT NULL,
            linked_details TEXT NOT NULL, correction_urls TEXT NOT NULL, updated INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS gemini_monitor_link(
            detail_url TEXT NOT NULL, linked_detail_url TEXT NOT NULL, first_seen INTEGER NOT NULL,
            last_seen INTEGER NOT NULL, PRIMARY KEY(detail_url,linked_detail_url));
        CREATE TABLE IF NOT EXISTS gemini_monitor_outbox(
            id INTEGER PRIMARY KEY AUTOINCREMENT, fingerprint TEXT NOT NULL UNIQUE,
            story_key TEXT NOT NULL, assessment TEXT NOT NULL, summary TEXT NOT NULL,
            source_url TEXT NOT NULL, detail_url TEXT NOT NULL, linkage TEXT NOT NULL,
            created INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending');
        CREATE UNIQUE INDEX IF NOT EXISTS gemini_monitor_event_once ON gemini_monitor_outbox(source_url,assessment);
    """)


def _choose_assessment(posts):
    relevant = [post for post in posts if post["classification"] != "out_of_scope"]
    if not relevant:
        return None
    corrections = [post for post in relevant if post["classification"] in ("correction", "cancelled", "delayed")]
    confirmed = [post for post in relevant if post["classification"] == "confirmed"]
    planned = [post for post in relevant if post["classification"] == "planned"]
    hints = [post for post in relevant if post["classification"] == "hint"]
    if confirmed:
        best = max(confirmed, key=lambda post: (post["published"],post["url"]))
        current = "confirmed"
    elif planned:
        best = max(planned, key=lambda post: (post["published"],post["url"]))
        current = "planned"
    elif hints:
        best = max(hints, key=lambda post: (post["published"],post["url"]))
        current = "hint"
    else:
        best = max(corrections, key=lambda post: (post["published"],post["url"]))
        current = "corrected"
    if corrections:
        newest_correction = max(corrections, key=lambda post: (post["published"], post["url"]))
        if newest_correction["published"] >= best["published"]:
            best, current = newest_correction, newest_correction["classification"] if newest_correction["classification"] in ("cancelled", "delayed") else "corrected"
    return current, best, sorted(post["url"] for post in corrections)


def _crawl(fetch, inspect, limit, authors):
    errors = []
    try:
        details = discover_details(fetch=fetch, limit=limit)
    except Exception as exc:
        return None, [{"source": "history", "error": str(exc)}]
    parsed = []
    for detail in details:
        try:
            path = detail[len("https://" + HISTORY_HOST):]
            html = fetch(HISTORY_HOST, path, "text/html", DETAIL_BYTES).decode("utf-8")
            item = parse_detail(html, detail, authors=authors)
        except Exception as exc:
            errors.append({"source": detail, "error": str(exc)})
            continue
        verified = []
        for lead in item["posts"]:
            try:
                original = inspect(lead["url"])
                if original["publisher"].lower() != lead["author"]:
                    raise ValueError("verified author does not match the archive lead")
                if abs(original["published"] - lead["archive_published"]) > 2:
                    raise ValueError("verified publication time does not match the archive lead")
                classification = classify_text(original["text"], archive_reply=lead["archive_role"] == "archive_reply")
                verified.append(lead | {"detail_url": detail, "published": original["published"],
                                        "text_sha256": original["original_sha256"],
                                        "text": original["text"], **classification})
            except Exception as exc:
                errors.append({"source": lead["url"], "error": str(exc)})
        item["posts"] = verified
        parsed.append(item)
    return parsed, errors



def fixture_handlers(root):
    """Build bounded local fixture fetch/inspect functions for CLI acceptance tests."""
    root = Path(root)
    originals = json.loads((root / "originals.json").read_bytes())
    if not isinstance(originals, dict) or len(originals) > 256:
        raise ValueError("fixture originals must be a bounded object")

    def fetch(host, path, media, limit):
        if host != HISTORY_HOST or media != "text/html":
            raise ValueError("fixture only serves the allowlisted history host")
        if path == HISTORY_PATH:
            target = root / "history.html"
        else:
            match = re.fullmatch(r"/resets/([a-z0-9-]{3,80})/", path)
            if not match:
                raise ValueError("fixture detail path is outside the reset namespace")
            target = root / "details" / (match[1] + ".html")
        data = target.read_bytes()
        if not 0 < len(data) <= limit:
            raise ValueError("fixture source size is outside the configured bound")
        return data

    def inspect(url):
        row = originals.get(url)
        if not isinstance(row, dict):
            raise ValueError("requested original is missing from fixture")
        text = row.get("text")
        publisher = row.get("publisher")
        published = row.get("published")
        if not isinstance(text, str) or not isinstance(publisher, str) or type(published) is not int:
            raise ValueError("invalid fixture original")
        return {"url": url, "publisher": publisher, "published": published, "text": text,
                "original_sha256": hashlib.sha256(text.encode()).hexdigest()}

    return fetch, inspect


def chinese_summary(post):
    labels = {"confirmed": "已核实公开来源：Gemini/Antigravity 全体用户配额重置确认",
              "planned": "计划或承诺：Gemini/Antigravity 重置尚未确认完成",
              "hint": "间接线索：未核实直接上下文，不代表个人额度或补偿",
              "corrected": "更正：Gemini/Antigravity 重置先前说法被修正",
              "cancelled": "取消：Gemini/Antigravity 重置计划被取消",
              "delayed": "延迟：Gemini/Antigravity 重置仍未完成"}
    return labels.get("corrected" if post["classification"] == "correction" else post["classification"], "间接线索：未核实直接上下文") + "；范围限公开全体 Gemini/Antigravity 声明；来源 " + post["url"]

def run(db, *, now=None, fetch=reset_sources.read, inspect=reset_sources.inspect,
        detail_limit=DETAIL_LIMIT, authors=AUTHORS):
    now = int(time.time()) if now is None else int(now)
    init_schema(db)
    parsed, errors = _crawl(fetch, inspect, detail_limit, authors)
    if errors:
        init_schema(db)
        with db:
            db.execute("INSERT OR IGNORE INTO gemini_monitor_meta VALUES('consecutive_failures','0')")
            row = db.execute("SELECT value FROM gemini_monitor_meta WHERE key='consecutive_failures'").fetchone()
            count = int(row[0]) + 1
            db.execute("INSERT OR REPLACE INTO gemini_monitor_meta VALUES('consecutive_failures',?)", (str(count),))
            db.execute("INSERT OR REPLACE INTO gemini_monitor_meta VALUES('last_error',?)", (errors[0]["error"][:240],))
        return {"status": "source_error", "errors": errors, "emitted": [], "baseline": False,
                "consecutive_failures": count, "note": "no posts, stories or success watermark were advanced"}
    db.execute("BEGIN IMMEDIATE")
    with db:
        return _fold_verified(db, parsed, now)


def _fold_verified(db, parsed, now):
    detail_set = {entry["detail_url"] for entry in parsed}
    stored = db.execute("""SELECT detail_url,url,story_key,author,published,classification,
        reason,summary,archive_role FROM gemini_monitor_post""").fetchall()
    detail_set.update(row[0] for row in stored)
    groups, seen_urls = {}, {}
    for row in stored:
        seen_urls[row[1]] = row[0]
    for item in parsed:
        here = item["detail_url"]
        for post in item["posts"]:
            prior_detail = seen_urls.setdefault(post["url"], here)
            _union(groups, here, prior_detail)
    for item in parsed:
        if len(item["promise_links"]) > 1:
            return {"status": "ambiguous_merge", "emitted": [], "baseline": False}
        for link in item["promise_links"]:
            if link in detail_set:
                _union(groups, item["detail_url"], link)
    for left, right in db.execute("SELECT detail_url,linked_detail_url FROM gemini_monitor_link"):
        if left in detail_set and right in detail_set:
            _union(groups, left, right)

    members = {}
    for url in detail_set:
        members.setdefault(_find(groups, url), []).append(url)
    stories = {}
    for item in parsed:
        component = sorted(members[_find(groups, item["detail_url"])])
        prior = [row for row in stored if row[0] in component]
        prior_keys = {row[2] for row in prior}
        if len(prior_keys) > 1:
            return {"status": "ambiguous_merge", "emitted": [], "baseline": False}
        fresh = [post for entry in parsed if entry["detail_url"] in component for post in entry["posts"]]
        root_ids = [post["url"].rsplit("/", 1)[1] for post in fresh if post["archive_role"] == "root"]
        story_key = next(iter(prior_keys)) if prior_keys else "x" + min(root_ids, key=int)
        if story_key in stories:
            continue
        by_url = {post["url"]: post for post in fresh}
        for row in prior:
            by_url.setdefault(row[1], {"url": row[1], "author": row[3], "published": row[4],
                "classification": row[5], "reason": row[6], "archive_role": row[8],
                "detail_url": row[0], "_stored": True})
        stories[story_key] = {"details": component, "posts": list(by_url.values())}
    emitted = []
    initialized = db.execute("SELECT value FROM gemini_monitor_meta WHERE key='initialized'").fetchone() is not None
    activation_row = db.execute("SELECT value FROM gemini_monitor_meta WHERE key='activation_utc'").fetchone()
    activation = int(activation_row[0]) if activation_row else now
    for item in parsed:
        for linked in item["promise_links"]:
            db.execute("""INSERT INTO gemini_monitor_link VALUES(?,?,?,?)
                ON CONFLICT(detail_url,linked_detail_url) DO UPDATE SET last_seen=excluded.last_seen""",
                (item["detail_url"], linked, now, now))
    for story_key, story in sorted(stories.items()):
        for post in story["posts"]:
            if post.get("_stored"):
                continue
            summary = chinese_summary(post)
            row = db.execute("SELECT text_sha256,published,classification FROM gemini_monitor_post WHERE url=?",
                             (post["url"],)).fetchone()
            immutable = (post["text_sha256"], post["published"], post["classification"])
            if row and tuple(row) != immutable:
                raise ValueError("verified post metadata changed")
            db.execute("""INSERT INTO gemini_monitor_post VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(url) DO UPDATE SET last_seen=excluded.last_seen""",
                (post["url"], story_key, post.get("detail_url", ""), post["author"], post["published"],
                 post["text_sha256"], post["classification"], post["reason"], summary,
                 post["archive_role"], now, now))
        chosen = _choose_assessment(story["posts"])
        if not chosen:
            continue
        assessment, best, corrections = chosen
        detail_url = best["detail_url"]
        linkage = "archive_unverified_story_link"
        linked = json.dumps(story["details"])
        correction_json = json.dumps(corrections)
        prior = db.execute("SELECT assessment,summary,source_url FROM gemini_monitor_story WHERE story_key=?",
                           (story_key,)).fetchone()
        db.execute("INSERT OR REPLACE INTO gemini_monitor_story VALUES(?,?,?,?,?,?,?,?,?)",
                   (story_key, assessment, chinese_summary(best), best["url"], detail_url,
                    linkage, linked, correction_json, now))
        rank = {"hint": 1, "delayed": 2, "planned": 2, "confirmed": 3, "corrected": 4, "cancelled": 4}
        changed = False
        if initialized and assessment in ALERTABLE and best["published"] > activation:
            if prior is None:
                changed = True
            elif rank[assessment] > rank.get(prior[0], 0):
                changed = True
            elif assessment in ("corrected", "cancelled") and tuple(prior)[:1] != (assessment,):
                changed = True
        if changed:
            material = "\0".join((story_key, assessment, best["url"], chinese_summary(best)))
            fingerprint = hashlib.sha256(material.encode()).hexdigest()
            cursor = db.execute("""INSERT OR IGNORE INTO gemini_monitor_outbox
                (fingerprint,story_key,assessment,summary,source_url,detail_url,linkage,created,status)
                VALUES(?,?,?,?,?,?,?,?,'pending')""",
                (fingerprint, story_key, assessment, chinese_summary(best), best["url"], detail_url, linkage, now))
            if cursor.rowcount:
                emitted.append({"id": cursor.lastrowid, "story_key": story_key, "assessment": assessment,
                                "summary": chinese_summary(best), "source_url": best["url"],
                                "detail_url": detail_url, "linkage": linkage,
                                "parent_verified": False})
    if not initialized:
        db.execute("INSERT INTO gemini_monitor_meta VALUES('initialized','1')")
    db.execute("INSERT OR REPLACE INTO gemini_monitor_meta VALUES('last_success',?)", (str(now),))
    db.execute("INSERT OR REPLACE INTO gemini_monitor_meta VALUES('activation_utc',?)", (str(activation),))
    db.execute("INSERT OR REPLACE INTO gemini_monitor_meta VALUES('consecutive_failures','0')")
    return {"status": "ok", "baseline": not initialized, "emitted": emitted,
            "details": len(parsed), "stories": len(stories)}


def pending(db):
    init_schema(db)
    rows = db.execute("""SELECT id,story_key,assessment,summary,source_url,detail_url,linkage,created
        FROM gemini_monitor_outbox WHERE status='pending' ORDER BY id""").fetchall()
    return [{"id": row[0], "story_key": row[1], "assessment": row[2], "summary": row[3],
             "source_url": row[4], "detail_url": row[5], "linkage": row[6], "created": row[7],
             "parent_verified": False} for row in rows]


def ack(db, ids):
    init_schema(db)
    if not isinstance(ids, list) or not ids or len(ids) > 100 or any(type(item) is not int for item in ids):
        raise ValueError("ack expects a bounded list of numeric outbox IDs")
    with db:
        count = db.execute("UPDATE gemini_monitor_outbox SET status='sent' WHERE status='pending' AND id IN (%s)" %
                           ",".join("?" for item in ids), ids).rowcount
    return {"acked": count}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--detail-limit", type=int, default=DETAIL_LIMIT)
    parser.add_argument("--fixture-dir", type=Path, help="read deterministic local public-source fixtures")
    parser.add_argument("--now", type=int, help="deterministic acceptance timestamp")
    action = parser.add_subparsers(dest="action", required=True)
    action.add_parser("run")
    action.add_parser("pending")
    acked = action.add_parser("ack")
    acked.add_argument("ids", type=int, nargs="+")
    args = parser.parse_args(argv)
    if not 1 <= args.detail_limit <= 24:
        parser.error("detail limit must be between 1 and 24")
    db = sqlite3.connect(args.db, timeout=10)
    try:
        if args.action == "run":
            if args.fixture_dir:
                fetch, inspect = fixture_handlers(args.fixture_dir)
                result = run(db, now=args.now, detail_limit=args.detail_limit, fetch=fetch, inspect=inspect,
                             authors={"fixtureofficial": "official", **_authors_public()})
            else:
                result = run(db, now=args.now, detail_limit=args.detail_limit)
        elif args.action == "pending":
            result = {"pending": pending(db)}
        else:
            result = ack(db, args.ids)
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(2, f"gemini reset monitor failed: {exc}\n")
    finally:
        db.close()
    print(json.dumps(result, ensure_ascii=False))
    return 2 if args.action == "run" and isinstance(result, dict) and result.get("status") != "ok" else 0


if __name__ == "__main__":
    raise SystemExit(main())
