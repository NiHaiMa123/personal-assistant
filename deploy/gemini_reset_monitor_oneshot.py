"""Deterministic CLI drill for the isolated Gemini reset monitor candidate."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

AUTHOR = "fixtureofficial"
HOST = "https://geminireset.com"


def post_url(number):
    return f"https://x.com/{AUTHOR}/status/{number}"


def detail(slug, number, stamp, text, extra=""):
    url = post_url(number)
    canonical = HOST + "/resets/" + slug + "/"
    doc = {"@graph": [{"@type": "SocialMediaPosting", "url": url,
                       "datePublished": "2026-11-20T00:00:00Z", "articleBody": text,
                       "author": {"@id": "https://geminireset.com/#person-" + AUTHOR}}]}
    # The fixture stamps are small integers; only relative ordering matters there.
    doc["@graph"][0]["datePublished"] = stamp
    return f'<link rel="canonical" href="{canonical}"><script type="application/ld+json">{json.dumps(doc)}</script>' + extra


def iso_stamp(value):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


def write_detail(root, slug, number, stamp, text, extra=""):
    canonical = HOST + "/resets/" + slug + "/"
    doc = {"@graph": [{"@type": "SocialMediaPosting", "url": post_url(number),
                       "datePublished": iso_stamp(stamp), "articleBody": text,
                       "author": {"@id": "https://geminireset.com/#person-" + AUTHOR}}]}
    (root/"details"/(slug+".html")).write_text(
        f'<link rel="canonical" href="{canonical}"><script type="application/ld+json">{json.dumps(doc)}</script>'+extra)


def write_fixture(root, order):
    (root/"history.html").write_text("".join(f'<a href="/resets/{slug}/">x</a>' for slug in order))


def run_cli(db, fixture, *args, now=None):
    extra=[] if now is None else ["--now",str(now)]
    cmd = [sys.executable, "-m", "assistant_cli.gemini_reset_monitor", "--db", str(db),
           "--fixture-dir", str(fixture), *extra, *args]
    result = subprocess.run(cmd, capture_output=True)
    assert result.returncode == 0, result.stderr.decode()
    return json.loads(result.stdout)


def main():
    with TemporaryDirectory() as folder:
        fixture = Path(folder)/"fixture"; (fixture/"details").mkdir(parents=True)
        db = Path(folder)/"monitor.sqlite"
        originals = {}
        def original(number, stamp, text):
            originals[post_url(number)] = {"publisher": AUTHOR, "published": stamp, "text": text}
            (fixture/"originals.json").write_text(json.dumps(originals))
        original(10, 100, "Reset everyone's Gemini quota on Antigravity.")
        write_detail(fixture, "2026-11-10", 10, 100, "Reset everyone's Gemini quota on Antigravity.")
        write_fixture(fixture, ["2026-11-10"])
        first = run_cli(db, fixture, "run", now=50)
        assert first["baseline"] and not first["emitted"]
        assert run_cli(db, fixture, "run", now=60)["emitted"] == []
        original(20, 200, "Will issue a reset for Gemini quota on Antigravity after migration.")
        write_detail(fixture, "2026-11-20-promise", 20, 200,
                     "Will issue a reset for Gemini quota on Antigravity after migration.")
        write_fixture(fixture, ["2026-11-20-promise", "2026-11-10"])
        planned = run_cli(db, fixture, "run", now=150)["emitted"]
        assert [row["assessment"] for row in planned] == ["planned"]
        assert run_cli(db, fixture, "run", now=160)["emitted"] == []
        original(21, 300, "Reset everyone's Gemini quota on Antigravity.")
        link = '<div>This reset delivers the promise posted on <a href="/resets/2026-11-20-promise/">Nov 20</a>.</div>'
        write_detail(fixture, "2026-11-21", 21, 300, "Reset everyone's Gemini quota on Antigravity.", link)
        write_fixture(fixture, ["2026-11-21", "2026-11-10", "2026-11-20-promise"])
        confirmed = run_cli(db, fixture, "run", now=250)["emitted"]
        assert len(confirmed) == 1 and confirmed[0]["assessment"] == "confirmed"
        assert confirmed[0]["story_key"] == "x20" and confirmed[0]["parent_verified"] is False
        assert run_cli(db, fixture, "run", now=260)["emitted"] == []
        rows = run_cli(db, fixture, "pending")["pending"]
        assert [row["assessment"] for row in rows] == ["planned", "confirmed"]
        acked = run_cli(db, fixture, "ack", str(rows[0]["id"]))
        assert acked == {"acked": 1}
        assert len(run_cli(db, fixture, "pending")["pending"]) == 1
    print("gemini-reset-monitor oneshot passed: baseline suppression, restart dedup, linked upgrade once, pending/ack CLI")


if __name__ == "__main__":
    main()
