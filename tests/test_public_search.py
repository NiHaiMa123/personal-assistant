import base64
import unittest
from urllib.parse import parse_qs, urlsplit

from assistant_cli import public_search


def ddg_fixture():
    target = "https%3A%2F%2Fdocs.example.org%2Frelease"
    return f"""
    <html><body><table>
    <tr><td><a rel="nofollow" href="//duckduckgo.com/l/?uddg={target}&amp;rut=abc" class='result-link'>Official <b>release</b> notes</a></td></tr>
    <tr><td class='result-snippet'>A <b>bounded</b> public snippet.</td></tr>
    <tr><td><a href="//duckduckgo.com/l/?uddg={target}&amp;rut=duplicate" class='result-link'>Duplicate</a></td></tr>
    <tr><td><a href="//duckduckgo.com/l/?uddg=http%3A%2F%2F192.168.1.1%2Fprivate&amp;rut=x" class='result-link'>Private address</a></td></tr>
    </table></body></html>
    """


def bing_url(target):
    encoded = base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
    return "https://www.bing.com/ck/a?!&&u=a1" + encoded + "&ntb=1"


def bing_fixture():
    return f"""
    <html><body><ol id="b_results"><li class="b_algo">
    <h2><a target="_blank" href="{bing_url('https://docs.example.org/release')}">Official release notes</a></h2>
    <p>A fallback public snippet.</p>
    </li></ol></body></html>
    """


class PublicSearchTests(unittest.TestCase):
    def test_duckduckgo_results_are_decoded_snipped_deduped_and_public(self):
        calls = []
        def reader(host, path):
            calls.append((host, path))
            return ddg_fixture()
        result = public_search.search("python release notes", limit=3, reader=reader)
        self.assertEqual((result["status"], result["engine"], result["result_count"]), ("ok", "duckduckgo-lite", 1))
        row = result["results"][0]
        self.assertEqual(row["title"], "Official release notes")
        self.assertEqual(row["url"], "https://docs.example.org/release")
        self.assertEqual(row["snippet"], "A bounded public snippet.")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "lite.duckduckgo.com")
        self.assertEqual(parse_qs(urlsplit(calls[0][1]).query)["q"], ["python release notes"])

    def test_bing_fallback_decodes_redirect_and_preserves_availability(self):
        calls = []
        def reader(host, path):
            calls.append(host)
            if "duckduckgo" in host:
                raise public_search.SearchError("http_202")
            return bing_fixture()
        result = public_search.search("python release notes", reader=reader)
        self.assertEqual((result["status"], result["engine"]), ("ok", "bing"))
        self.assertEqual(result["results"][0]["url"], "https://docs.example.org/release")
        self.assertEqual(result["results"][0]["snippet"], "A fallback public snippet.")
        self.assertEqual(calls, ["lite.duckduckgo.com", "www.bing.com"])

    def test_no_results_and_backend_failure_are_distinct(self):
        empty = public_search.search("public fixture", reader=lambda host, path: "<html>No results</html>")
        self.assertEqual((empty["status"], empty["result_count"]), ("no_results", 0))
        def broken(host, path):
            raise public_search.SearchError("timeout")
        failed = public_search.search("public fixture", reader=broken)
        self.assertEqual((failed["status"], failed["reason"]), ("unavailable", "duckduckgo-lite:timeout,bing:timeout"))

    def test_query_validation_rejects_private_material_and_oversize(self):
        for query in ("", "x" * 121, "read /home/owner/notes", r"C:\\Users\\owner", "token sk-abcdef123456", "mail me a@example.org"):
            with self.subTest(query=query), self.assertRaises(ValueError):
                public_search.validate_query(query)
        self.assertEqual(public_search.validate_query("  Python   3.12   release  "), "Python 3.12 release")

    def test_openable_url_rejects_credentials_loopback_and_nonweb_schemes(self):
        for raw in ("file:///etc/passwd", "https://user:pass@example.org/x", "http://127.0.0.1/admin",
                    "http://10.0.0.8/private", "https://localhost/internal"):
            self.assertIsNone(public_search.openable_url(raw))
        self.assertEqual(public_search.openable_url("https://example.org/x#section"), "https://example.org/x#section")


if __name__ == "__main__":
    unittest.main()
