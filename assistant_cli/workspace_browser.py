"""Bounded, workspace-confined Playwright browser capture.

The CLI accepts one public HTTP(S) URL or one HTML file inside the workspace,
extracts title/text, and writes a PNG screenshot plus a text extraction file in
that workspace.  It intentionally provides no persistent profile, downloads,
or interactive browsing.
"""

import argparse
import fcntl
import json
import os
from pathlib import Path
import socket
import sys
import time
from urllib.parse import urlparse, urlunparse

BROWSER_VENV = Path("/opt/pa-browser-venv")
BROWSERS_PATH = Path("/opt/ms-playwright")
MAX_TEXT = 20000
MAX_WALL_SECONDS = 20


def _load_playwright():
    try:
        from playwright.sync_api import sync_playwright
        return sync_playwright
    except ModuleNotFoundError:
        for site in sorted(BROWSER_VENV.glob("lib/python*/site-packages")):
            if str(site) not in sys.path:
                sys.path.insert(0, str(site))
        try:
            from playwright.sync_api import sync_playwright
            return sync_playwright
        except ModuleNotFoundError as exc:
            raise RuntimeError("Playwright is not installed in /opt/pa-browser-venv") from exc


def _public_ip(value):
    import ipaddress
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    return ip.is_global


def validate_http_url(url, resolver=socket.getaddrinfo, allow_private=False):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("only public http/https URLs are allowed")
    if parsed.username or parsed.password:
        raise ValueError("URL credentials are not allowed")
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host or host == "localhost" or host.endswith((".local", ".internal", ".lan")):
        raise ValueError("local hostnames are not allowed")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if port not in (80, 443) and not allow_private:
        raise ValueError("only standard http/https ports are allowed")
    try:
        infos = resolver(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("hostname does not resolve") from exc
    addresses = {item[4][0] for item in infos}
    if not addresses or (not allow_private and not all(_public_ip(address) for address in addresses)):
        raise ValueError("URL does not resolve only to public addresses")
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.params,
                       parsed.query, ""))


def resolve_target(target, workspace, allow_private=False):
    workspace = Path(workspace).resolve()
    if target.startswith(("http://", "https://")):
        return validate_http_url(target, allow_private=allow_private), "web"
    candidate = Path(target)
    if not candidate.is_absolute():
        candidate = workspace / candidate
    resolved = candidate.resolve()
    try:
        resolved.relative_to(workspace)
    except ValueError as exc:
        raise ValueError("local HTML must stay inside the workspace") from exc
    if resolved.is_symlink() or not resolved.is_file() or resolved.suffix.lower() not in (".html", ".htm"):
        raise ValueError("local target must be an HTML file inside the workspace")
    return resolved.as_uri(), "file"


class WorkspaceLock:
    def __init__(self, workspace):
        self.path = Path(workspace) / ".workspace-browser.lock"
        self.handle = self.path.open("a+b")

    def acquire(self):
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.handle.close()
            raise RuntimeError("another workspace browser capture is already running") from exc
        return self

    def close(self):
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def capture(target, workspace, timeout_ms=10000, output_name=None):
    workspace = Path(workspace).resolve()
    workspace.mkdir(mode=0o700, parents=True, exist_ok=True)
    timeout_ms = int(timeout_ms)
    if not 1000 <= timeout_ms <= 15000:
        raise ValueError("browser timeout must be 1..15 seconds")
    allow_private = os.environ.get("PA_BROWSER_ALLOW_PRIVATE") == "1"
    url, source_kind = resolve_target(target, workspace, allow_private=allow_private)
    lock = WorkspaceLock(workspace).acquire()
    started = time.monotonic()
    browser = None
    try:
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(BROWSERS_PATH))
        sync_playwright = _load_playwright()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=[
                "--disable-dev-shm-usage", "--disable-gpu", "--disable-extensions",
                "--disable-background-networking", "--disable-component-update",
                "--renderer-process-limit=1", "--no-first-run",
            ])
            context = browser.new_context(viewport={"width": 1280, "height": 720},
                                          accept_downloads=False, ignore_https_errors=False)
            context.set_default_timeout(timeout_ms)
            page = context.new_page()
            if source_kind == "web":
                def guard(route):
                    try:
                        validate_http_url(route.request.url, allow_private=allow_private)
                    except ValueError:
                        route.abort()
                    else:
                        route.continue_()
                page.route("**/*", guard)
            page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            remaining = max(1000, timeout_ms - elapsed_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=min(3000, remaining))
            except Exception:
                pass
            title = (page.title() or "")[:300]
            try:
                text = page.locator("body").inner_text(timeout=1500)[:MAX_TEXT]
            except Exception:
                text = ""
            name = output_name or f"browser-{int(time.time())}"
            if not name.replace("-", "").replace("_", "").isalnum() or len(name) > 80:
                raise ValueError("invalid output name")
            png = workspace / f"{name}.png"
            txt = workspace / f"{name}.txt"
            page.screenshot(path=str(png), full_page=False, timeout=timeout_ms, type="png")
            txt.write_text(json.dumps({"source": target, "final_url": page.url, "title": title,
                                       "text": text}, ensure_ascii=False, indent=2), encoding="utf-8")
            if time.monotonic() - started > MAX_WALL_SECONDS:
                raise TimeoutError("browser capture exceeded strict wall clock bound")
            return {"status": "ok", "title": title, "text": text[:4000],
                    "final_url": page.url, "screenshot": png.name, "extraction": txt.name,
                    "bytes": png.stat().st_size}
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        lock.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Capture one bounded workspace browser page")
    parser.add_argument("target")
    parser.add_argument("--workspace", default=os.getcwd())
    parser.add_argument("--timeout-ms", type=int, default=10000)
    parser.add_argument("--output")
    args = parser.parse_args(argv)
    try:
        result = capture(args.target, args.workspace, args.timeout_ms, args.output)
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
