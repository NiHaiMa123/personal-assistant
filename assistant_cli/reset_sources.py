"""Discover public reset leads and inspect their originals without account access."""

import argparse
from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import http.client
import json
import re
from urllib.parse import urlencode

from .public_brief import release_evidence


X_POST = re.compile(r"https://x\.com/([a-zA-Z0-9_]{1,15})/status/([1-9][0-9]{0,19})")
GEMINI_RELEASE = re.compile(r"https://github\.com/google-gemini/gemini-cli/releases/tag/([a-zA-Z0-9._-]{1,100})")
GEMINI_PUBLISHER = "github:google-gemini/gemini-cli"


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
    args = parser.parse_args(argv)
    try:
        result = discover(args.product) if args.action == "discover" else inspect(args.url)
    except (ValueError, OSError, http.client.HTTPException) as exc:
        parser.exit(2, f"source inspection failed: {exc}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
