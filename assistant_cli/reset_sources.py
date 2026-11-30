"""Discover public reset leads and inspect their originals without account access."""

import argparse
from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import http.client
import json
from pathlib import Path
import re
from urllib.parse import urlencode

from .public_brief import release_evidence


X_POST = re.compile(r"https://x\.com/([a-zA-Z0-9_]{1,15})/status/([1-9][0-9]{0,19})")
GEMINI_RELEASE = re.compile(r"https://github\.com/google-gemini/gemini-cli/releases/tag/([a-zA-Z0-9._-]{1,100})")
GEMINI_PUBLISHER = "github:google-gemini/gemini-cli"


def _post_id(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}", value) is not None


class LookupExport:
    """Read a local X v2 Post Lookup response; only selected public posts enter the ledger."""

    def __init__(self, path):
        with Path(path).open("rb") as stream:
            raw = stream.read(131073)
        if len(raw) > 131072:
            raise ValueError("lookup export exceeds 128 KiB")
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("includes"), dict):
            raise ValueError("lookup export must include expanded public authors")
        posts = data.get("data")
        self.posts = self._index([posts] if isinstance(posts, dict) else posts)
        self.users = self._index(data["includes"].get("users"))

    @staticmethod
    def _index(rows):
        if not isinstance(rows, list) or not rows or len(rows) > 256:
            raise ValueError("lookup export needs a bounded list of posts and authors")
        indexed = {}
        for row in rows:
            if not isinstance(row, dict) or not _post_id(row.get("id")) or row["id"] in indexed:
                raise ValueError("invalid or duplicate lookup ID")
            indexed[row["id"]] = row
        return indexed

    def inspect(self, url):
        match = X_POST.fullmatch(url)
        if not match:
            raise ValueError("expected a canonical public X post URL")
        post = self.posts.get(match[2])
        if not post or not _post_id(post.get("author_id")):
            raise ValueError("requested original is missing from lookup export")
        author = self.users.get(post["author_id"], {})
        name = author.get("username")
        if not isinstance(name, str) or name.lower() != match[1].lower() or author.get("protected") is not False:
            raise ValueError("lookup author or public visibility does not match")
        root, refs = post.get("conversation_id"), post.get("referenced_tweets", [])
        if not _post_id(root) or not isinstance(refs, list):
            raise ValueError("missing or invalid thread metadata")
        parent = None
        for ref in refs:
            if not isinstance(ref, dict) or not _post_id(ref.get("id")):
                raise ValueError("invalid referenced post")
            if ref.get("type") == "quoted":
                continue
            if ref.get("type") != "replied_to" or parent is not None:
                raise ValueError("repost or ambiguous reply cannot establish authorship and context")
            parent = ref["id"]
        if (parent is None) != (root == post["id"]) or parent == post["id"]:
            raise ValueError("conversation root and direct reply disagree")
        body = post.get("text")
        if "note_tweet" in post:
            note = post["note_tweet"]
            body = note.get("text") if isinstance(note, dict) else None
        if not isinstance(body, str) or not body.strip() or len(body.encode()) > 65536:
            raise ValueError("missing or oversized original text")
        raw_time = post.get("created_at")
        if not isinstance(raw_time, str):
            raise ValueError("missing publication time")
        stamp = datetime.fromisoformat(raw_time)
        if stamp.tzinfo is None:
            raise ValueError("publication time needs a time zone")
        return {"url": url, "publisher": name.lower(), "published": int(stamp.timestamp()),
                "text": body, "original_sha256": hashlib.sha256(body.encode()).hexdigest(),
                "conversation_id": root, "parent_id": parent}


def read(host, path, media, limit):
    connection = http.client.HTTPSConnection(host, timeout=8)
    try:
        connection.request("GET", path, headers={"Accept": media, "User-Agent": "pa-public-source-review"})
        response = connection.getresponse()
        if response.status != 200 or response.headers.get_content_type() != media:
            raise ValueError("public source unavailable")
        data = response.read(limit + 1)
        if not 0 < len(data) <= limit:
            raise ValueError("unexpected public source size")
        return data
    finally:
        connection.close()


class TimelineLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = set()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            url = dict(attrs).get("href") or ""
            match = X_POST.fullmatch(url)
            if match and match[1].lower() == "thsottiaux":
                self.links.add("https://x.com/thsottiaux/status/" + match[2])


class EmbeddedPost(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_quote = self.in_text = False
        self.paragraphs = 0
        self.parts = []
        self.permalinks = []

    def handle_starttag(self, tag, attrs):
        if tag == "blockquote":
            self.in_quote = "twitter-tweet" in (dict(attrs).get("class") or "").split()
        elif self.in_quote and tag == "p":
            self.in_text = True
            self.paragraphs += 1
        elif self.in_text and tag == "br":
            self.parts.append("\n")
        elif self.in_quote and not self.in_text and tag == "a":
            self.permalinks.append((dict(attrs).get("href") or "").partition("?")[0])

    def handle_endtag(self, tag):
        if tag in ("blockquote", "p"):
            self.in_text = False
        if tag == "blockquote":
            self.in_quote = False

    def handle_data(self, data):
        if self.in_quote and self.in_text:
            self.parts.append(data)


def discover(product, *, fetch=read):
    if product == "codex":
        parser = TimelineLinks()
        parser.feed(fetch("codexresets.net", "/", "text/html", 2 * 1024 * 1024).decode())
        parser.close()
        if not parser.links:
            raise ValueError("timeline contains no recognized public post links")
        return sorted(parser.links, key=lambda url: int(url.rsplit("/", 1)[1]), reverse=True)
    if product != "gemini":
        raise ValueError("unsupported discovery source")
    row = json.loads(fetch("api.github.com", "/repos/google-gemini/gemini-cli/releases/latest",
                           "application/json", 1024 * 1024))
    return [release_evidence(row, datetime.now(timezone.utc), "gemini-cli")[1]]


def inspect(url, *, fetch=read):
    post = X_POST.fullmatch(url)
    release = GEMINI_RELEASE.fullmatch(url)
    if post:
        params = urlencode({"url": url, "omit_script": "true", "hide_thread": "true"})
        data = json.loads(fetch("publish.x.com", "/oembed?" + params, "application/json", 64 * 1024))
        if (not isinstance(data, dict) or data.get("url") != url
                or data.get("author_url") != "https://x.com/" + post[1] or not isinstance(data.get("html"), str)):
            raise ValueError("original post or publisher does not match")
        parser = EmbeddedPost()
        parser.feed(data["html"])
        parser.close()
        if parser.paragraphs != 1 or parser.in_quote or url not in parser.permalinks:
            raise ValueError("unexpected embedded post")
        body = "".join(parser.parts).strip()
        publisher = post[1].lower()
        published = ((int(post[2]) >> 22) + 1288834974657) // 1000
    elif release:
        data = json.loads(fetch("api.github.com", "/repos/google-gemini/gemini-cli/releases/tags/" + release[1],
                                "application/json", 1024 * 1024))
        tag, source, timestamp = release_evidence(data, datetime.now(timezone.utc), "gemini-cli")
        if source != url or not isinstance(data.get("body"), str):
            raise ValueError("release does not match requested original")
        name = data.get("name") or tag
        if not isinstance(name, str):
            raise ValueError("invalid release title")
        body = name + "\n" + data["body"]
        publisher, published = GEMINI_PUBLISHER, int(timestamp.timestamp())
    else:
        raise ValueError("unsupported public permalink")
    if not body or len(body.encode()) > 65536:
        raise ValueError("expected a bounded public statement")
    return {"url": url, "publisher": publisher, "published": published, "text": body,
            "reply_context": "check_original_thread" if post else "release_note",
            "original_sha256": hashlib.sha256(body.encode()).hexdigest()}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("discover").add_argument("product", choices=("codex", "gemini"))
    actions.add_parser("inspect").add_argument("url")
    exported = actions.add_parser("inspect-lookup", help="inspect a public post in a local v2 lookup export")
    exported.add_argument("lookup", type=Path)
    exported.add_argument("url")
    args = parser.parse_args(argv)
    try:
        if args.action == "inspect-lookup":
            result = LookupExport(args.lookup).inspect(args.url)
        else:
            result = discover(args.product) if args.action == "discover" else inspect(args.url)
    except (ValueError, OSError, http.client.HTTPException) as exc:
        parser.exit(2, f"source inspection failed: {exc}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
