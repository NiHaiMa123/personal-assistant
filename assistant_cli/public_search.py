"""Bounded anonymous public-keyword search for the owner agent."""
import argparse
import base64
import binascii
from html.parser import HTMLParser
import http.client
import ipaddress
import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit

ENGINE = "duckduckgo-lite"
HOST = "lite.duckduckgo.com"
MAX_QUERY = 120
MAX_RESPONSE = 128 * 1024
MAX_RESULTS = 5
MAX_TITLE = 200
MAX_SNIPPET = 500
MAX_URL = 2048
PRIVATE_MARKERS = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-|ghp_|github_pat_)[A-Za-z0-9_-]{8,}"
    r"|/home/|/var/lib/|/run/credentials|credentials\.toml|[A-Za-z]:\\"
    r"|\b(?:10|127)\.\d{1,3}\.\d{1,3}\.\d{1,3}\b|\b192\.168\.\d{1,3}\.\d{1,3}\b"
    r"|\b172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", re.I)


class SearchError(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def validate_query(query):
    if not isinstance(query, str):
        raise ValueError("expected public keywords")
    text = " ".join(query.split())
    if not text or len(text) > MAX_QUERY or not text.isprintable():
        raise ValueError("expected 1-120 printable public keywords")
    if PRIVATE_MARKERS.search(text):
        raise ValueError("query contains private or credential-like material")
    return text


def read_host(host, path, *, limit=MAX_RESPONSE, timeout=8):
    connection = http.client.HTTPSConnection(host, timeout=timeout)
    try:
        connection.request("GET", path, headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64)",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
        })
        response = connection.getresponse()
        if response.status != 200:
            raise SearchError(f"http_{response.status}")
        content_type = (response.getheader("content-type") or "").split(";", 1)[0].strip().casefold()
        if content_type not in ("text/html", "application/xhtml+xml"):
            raise SearchError("unexpected_content_type")
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise SearchError("response_over_budget")
        return raw.decode("utf-8", "replace")
    except (OSError, http.client.HTTPException) as exc:
        raise SearchError(type(exc).__name__) from None
    finally:
        connection.close()


def bing_target(parts):
    raw = parse_qs(parts.query).get("u", [""])[0]
    if not raw.startswith("a1"):
        return None
    payload = raw[2:]
    try:
        return base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode()
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None


def openable_url(raw):
    if not isinstance(raw, str) or len(raw) > MAX_URL or any(ch.isspace() for ch in raw):
        return None
    if raw.startswith("//"):
        raw = "https:" + raw
    parts = urlsplit(raw)
    host0 = (parts.hostname or "").casefold()
    if host0.endswith("duckduckgo.com") and parts.path.startswith("/l/"):
        target = parse_qs(parts.query).get("uddg", [""])[0]
        if not target:
            return None
        parts = urlsplit(target)
    elif host0.endswith("bing.com") and parts.path.startswith("/ck/"):
        target = bing_target(parts)
        if not target:
            return None
        parts = urlsplit(target)
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not host or parts.username is not None or parts.password is not None:
        return None
    try:
        address = ipaddress.ip_address(host.strip("[]"))
        if not address.is_global:
            return None
    except ValueError:
        if host.casefold() in ("localhost", "localhost.localdomain") or host.casefold().endswith((".local", ".internal")):
            return None
    return parts.geturl()[:MAX_URL]


class LiteResults(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.href = None
        self.title_parts = []
        self.snippet_open = False
        self.snippet_parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "a" and "result-link" in classes:
            self.href = attrs.get("href")
            self.title_parts = []
        elif tag == "td" and "result-snippet" in classes:
            self.snippet_open = True
            self.snippet_parts = []

    def handle_data(self, data):
        if self.href is not None:
            self.title_parts.append(data)
        elif self.snippet_open:
            self.snippet_parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.href is not None:
            title = " ".join("".join(self.title_parts).split())
            url = openable_url(self.href)
            if title and url:
                self.rows.append({"title": title[:MAX_TITLE], "url": url, "snippet": ""})
            self.href = None
            self.title_parts = []
        elif tag == "td" and self.snippet_open:
            snippet = " ".join("".join(self.snippet_parts).split())[:MAX_SNIPPET]
            for row in reversed(self.rows):
                if not row["snippet"]:
                    row["snippet"] = snippet
                    break
            self.snippet_open = False
            self.snippet_parts = []




class BingResults(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.heading = False
        self.href = None
        self.title_parts = []
        self.snippet_open = False
        self.snippet_parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "h2":
            self.heading = True
        elif tag == "a" and self.heading and attrs.get("href"):
            self.href = attrs["href"]
            self.title_parts = []
        elif tag == "p" and self.rows and not self.rows[-1]["snippet"]:
            self.snippet_open = True
            self.snippet_parts = []

    def handle_data(self, data):
        if self.href is not None:
            self.title_parts.append(data)
        elif self.snippet_open:
            self.snippet_parts.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.href is not None:
            title = " ".join("".join(self.title_parts).split())
            url = openable_url(self.href)
            if title and url:
                self.rows.append({"title": title[:MAX_TITLE], "url": url, "snippet": ""})
            self.href = None
            self.title_parts = []
        elif tag == "h2":
            self.heading = False
        elif tag == "p" and self.snippet_open:
            self.rows[-1]["snippet"] = " ".join("".join(self.snippet_parts).split())[:MAX_SNIPPET]
            self.snippet_open = False
            self.snippet_parts = []


def dedupe(rows, limit):
    result, seen = [], set()
    for row in rows:
        key = row["url"].split("#", 1)[0].rstrip("/")
        if key not in seen:
            seen.add(key)
            result.append(row)
            if len(result) == limit:
                break
    return result


def parse_results(document, limit=MAX_RESULTS, parser_type=LiteResults):
    parser = parser_type()
    parser.feed(document)
    parser.close()
    return dedupe(parser.rows, limit)


def search(query, *, limit=3, reader=read_host):
    if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        raise ValueError("expected 1-5 results")
    text = validate_query(query)
    encoded = urlencode({"q": text})
    backends = ((ENGINE, HOST, "/lite/?" + encoded, LiteResults),
                ("bing", "www.bing.com", "/search?" + encoded, BingResults))
    errors = []
    for engine, host, path, parser_type in backends:
        try:
            document = reader(host, path)
        except SearchError as error:
            errors.append(engine + ":" + error.reason)
            continue
        rows = parse_results(document, limit, parser_type)
        if rows:
            return {"status": "ok", "engine": engine, "results": rows, "result_count": len(rows)}
    result = {"status": "no_results" if not errors else "unavailable", "engine": ENGINE, "results": []}
    if errors:
        result["reason"] = ",".join(errors)
    result["result_count"] = 0
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query", help="public keywords only; never private history, paths, identities or secrets")
    parser.add_argument("--limit", type=int, default=3)
    args = parser.parse_args(argv)
    try:
        result = search(args.query, limit=args.limit)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in ("ok", "no_results") else 2


if __name__ == "__main__":
    raise SystemExit(main())
