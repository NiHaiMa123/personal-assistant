from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest

from assistant_cli import workspace_browser


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"<html><head><title>isolated title</title></head><body>isolated browser text</body></html>"
        self.send_response(200)
        self.send_header("content-type", "text/html")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class WorkspaceBrowserTests(unittest.TestCase):
    def test_ssrf_rejects_loopback_and_private_resolution(self):
        with self.assertRaisesRegex(ValueError, "local hostnames|public"):
            workspace_browser.validate_http_url("http://localhost/")
        def resolver(host, port, type):
            return [(2, 1, 6, "", ("10.0.0.8", port))]
        with self.assertRaisesRegex(ValueError, "public"):
            workspace_browser.validate_http_url("https://example.test/", resolver=resolver)
        with self.assertRaisesRegex(ValueError, "credentials"):
            workspace_browser.validate_http_url("https://user:pass@example.com/")

    def test_local_html_capture_stays_in_workspace_and_writes_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            html = workspace / "page.html"
            html.write_text("<title>local title</title><body>local html text</body>", encoding="utf-8")
            result = workspace_browser.capture("page.html", workspace, output_name="local_capture")
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["title"], "local title")
            self.assertIn("local html text", result["text"])
            png = workspace / result["screenshot"]
            self.assertTrue(png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertLess(len(result["screenshot"]), 100)

    def test_isolated_local_http_capture_with_explicit_test_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            old = os.environ.get("PA_BROWSER_ALLOW_PRIVATE")
            os.environ["PA_BROWSER_ALLOW_PRIVATE"] = "1"
            try:
                result = workspace_browser.capture(f"http://127.0.0.1:{server.server_port}/",
                                                   tmp, output_name="http_capture")
            finally:
                if old is None:
                    os.environ.pop("PA_BROWSER_ALLOW_PRIVATE", None)
                else:
                    os.environ["PA_BROWSER_ALLOW_PRIVATE"] = old
            self.assertEqual(result["title"], "isolated title")
            self.assertIn("isolated browser text", result["text"])
            extraction = json.loads((Path(tmp) / result["extraction"]).read_text(encoding="utf-8"))
            self.assertEqual(extraction["title"], "isolated title")
            self.assertTrue((Path(tmp) / result["screenshot"]).is_file())

    def test_single_instance_lock_is_exclusive(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = workspace_browser.WorkspaceLock(tmp).acquire()
            try:
                with self.assertRaisesRegex(RuntimeError, "already running"):
                    workspace_browser.WorkspaceLock(tmp).acquire()
            finally:
                lock.close()


if __name__ == "__main__":
    unittest.main()
