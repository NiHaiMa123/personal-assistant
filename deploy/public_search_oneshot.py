"""Synthetic and optional live checks for bounded public-keyword search."""
import argparse
import base64
import http.client
import json
from urllib.parse import urlsplit

from assistant_cli import public_search


def ddg_fixture():
    target = "https%3A%2F%2Fdocs.example.org%2Frelease"
    return f"""
    <table><tr><td><a href="//duckduckgo.com/l/?uddg={target}&amp;rut=secret-rut" class='result-link'>Official release notes</a></td></tr>
    <tr><td class='result-snippet'>A bounded public snippet.</td></tr>
    <tr><td><a href="//duckduckgo.com/l/?uddg=http%3A%2F%2F192.168.1.1%2Fprivate&amp;rut=x" class='result-link'>Private address</a></td></tr></table>
    """


def bing_url(target):
    encoded = base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
    return "https://www.bing.com/ck/a?!&&u=a1" + encoded + "&ntb=1"


def bing_fixture():
    return ("<ol id='b_results'><li class='b_algo'><h2><a href='" +
            bing_url("https://docs.example.org/release") + "'>Fallback release notes</a></h2>" +
            "<p>A fallback snippet.</p></li></ol>")


def synthetic_check():
    result = public_search.search("python release notes", reader=lambda host, path: ddg_fixture())
    assert result["status"] == "ok" and result["engine"] == "duckduckgo-lite"
    assert result["results"][0]["url"] == "https://docs.example.org/release"
    encoded = json.dumps(result)
    assert "rut" not in encoded and "192.168" not in encoded and "secret" not in encoded
    def fallback(host, path):
        if "duckduckgo" in host:
            raise public_search.SearchError("http_202")
        return bing_fixture()
    backed = public_search.search("python release notes", reader=fallback)
    assert backed["status"] == "ok" and backed["engine"] == "bing"
    for bad in ("read /home/owner/notes", "token sk-abcdef123456", "me a@example.org"):
        try:
            public_search.validate_query(bad)
        except ValueError:
            pass
        else:
            raise AssertionError("private query accepted")


def open_python_source(url):
    parts = urlsplit(url)
    assert parts.scheme == "https" and (parts.hostname or "").endswith("python.org")
    connection = http.client.HTTPSConnection(parts.hostname, timeout=8)
    try:
        connection.request("GET", parts.path or "/", headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"})
        response = connection.getresponse()
        assert response.status == 200
        body = response.read(64 * 1024).decode("utf-8", "replace")
        assert "Python 3.12" in body
    finally:
        connection.close()


def public_check():
    result = public_search.search("Python 3.12 release notes", limit=3)
    assert result["status"] == "ok", result
    source = next((row["url"] for row in result["results"] if "python.org" in row["url"]), None)
    assert source, result
    open_python_source(source)
    return result, source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public", action="store_true", help="also use the live public search and Python documentation")
    args = parser.parse_args()
    synthetic_check()
    if args.public:
        result, source = public_check()
        print("public search check passed:", result["engine"], "source", source)
    print("public-search oneshot passed: bounded public keywords, redirect decoding, fallback availability,"
          " private-input rejection and no redirect-token leakage")


if __name__ == "__main__":
    main()
