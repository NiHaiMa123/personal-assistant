from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from assistant_cli.gemini_reset_monitor import run, pending

AUTHOR = "fixtureofficial"
HOST = "https://geminireset.com"


def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z")


def posting(url, stamp, text, root=True):
    author = url.split("/")[3]
    base = {"@type": "SocialMediaPosting", "url": url, "datePublished": iso(stamp),
            "author": {"@id": "https://geminireset.com/#person-" + author}}
    base["articleBody" if root else "text"] = text
    return base


def detail(slug, root_post, comments=(), extra=""):
    url = HOST + "/resets/" + slug + "/"
    root = posting(root_post[0], root_post[1], root_post[2])
    if comments:
        root["comment"] = [posting(*comment, root=False) for comment in comments]
    doc = json.dumps({"@graph": [root]}, ensure_ascii=False)
    return (f'<link rel="canonical" href="{url}"><script type="application/ld+json">{doc}</script>' + extra)


class Fixture:
    def __init__(self):
        self.details = {}
        self.originals = {}
        self.order = []

    def add_post(self, number, stamp, text):
        url = f"https://x.com/{AUTHOR}/status/{number}"
        self.originals[url] = {"publisher": AUTHOR, "published": stamp, "text": text,
                               "original_sha256": hashlib.sha256(text.encode()).hexdigest()}
        return url

    def add(self, slug, number, stamp, text, comments=(), extra="", first=False):
        url = self.add_post(number, stamp, text)
        comment_rows = []
        for cnum, cstamp, ctext in comments:
            curl = self.add_post(cnum, cstamp, ctext)
            comment_rows.append((curl, cstamp, ctext))
        self.details[slug] = detail(slug, (url, stamp, text), comment_rows, extra)
        entry = (slug, number)
        self.order.insert(0 if first else len(self.order), entry)
        return url

    def fetch(self, host, path, media, limit):
        assert host == "geminireset.com" and media == "text/html"
        if path == "/history/":
            links = "".join(f'<a href="/resets/{slug}/">x</a>' for slug, number in self.order)
            return links.encode()
        slug = path.strip("/").split("/")[-1]
        if slug not in self.details:
            raise ValueError("missing detail")
        return self.details[slug].encode()

    def inspect(self, url):
        if url not in self.originals:
            raise ValueError("missing original")
        return self.originals[url] | {"url": url}

    def run(self, db, now=50):
        return run(db, now=now, fetch=self.fetch, inspect=self.inspect,
                   authors={AUTHOR: "official"}, detail_limit=8)


class GeminiResetMonitorTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = tmp.name + "/monitor.sqlite"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.fx = Fixture()

    def reopen(self):
        self.db.close()
        self.db = sqlite3.connect(self.path)

    def test_baseline_dedup_restart_upgrade_once_and_out_of_order_linkage(self):
        self.fx.add("2026-11-10", 10, 100, "Reset everyone's Gemini quota on Antigravity.")
        first = self.fx.run(self.db)
        self.assertTrue(first["baseline"] and not first["emitted"])
        self.reopen()
        self.assertFalse(self.fx.run(self.db)["emitted"])
        promise = "Will issue a reset for Gemini quota on Antigravity after migration."
        self.fx.add("2026-11-20-promise", 20, 200, promise)
        planned = self.fx.run(self.db, now=1100)["emitted"]
        self.assertEqual([row["assessment"] for row in planned], ["planned"])
        self.reopen()
        self.assertFalse(self.fx.run(self.db, now=1200)["emitted"])
        link = '<div>This reset delivers the promise posted on <a href="/resets/2026-11-20-promise/">Nov 20</a>.</div>'
        confirm = "Reset everyone's Gemini quota on Antigravity."
        self.fx.add("2026-11-21", 21, 300, confirm, extra=link, first=True)
        upgraded = self.fx.run(self.db, now=1300)["emitted"]
        self.assertEqual(len(upgraded), 1)
        self.assertEqual((upgraded[0]["story_key"], upgraded[0]["assessment"]), ("x20", "confirmed"))
        self.assertEqual(upgraded[0]["linkage"], "archive_unverified_story_link")
        self.assertFalse(upgraded[0]["parent_verified"])
        self.reopen()
        self.assertFalse(self.fx.run(self.db, now=1400)["emitted"])
        self.assertEqual([row["assessment"] for row in pending(self.db)], ["planned", "confirmed"])

    def test_unrelated_post_and_ambiguous_reply_do_not_become_confirmation(self):
        self.fx.add("2026-11-10", 10, 100, "A completely unrelated product update.")
        self.assertTrue(self.fx.run(self.db)["baseline"])
        self.fx.add("2026-11-20-promise", 20, 200,
                    "Will issue a reset for Gemini quota on Antigravity after migration.",
                    comments=[(21, 250, "It happened!")])
        emitted = self.fx.run(self.db, now=1100)["emitted"]
        self.assertEqual([row["assessment"] for row in emitted], ["planned"])
        self.assertNotIn("confirmed", [row["assessment"] for row in emitted])

    def test_failed_feed_or_original_preserves_state_and_never_looks_like_zero(self):
        self.fx.add("2026-11-10", 10, 100, "Reset everyone's Gemini quota on Antigravity.")
        self.fx.run(self.db)
        self.fx.add("2026-11-20-promise", 20, 200,
                    "Will issue a reset for Gemini quota on Antigravity after migration.")
        del self.fx.originals[f"https://x.com/{AUTHOR}/status/20"]
        failed = self.fx.run(self.db, now=1100)
        self.assertEqual(failed["status"], "source_error")
        self.assertEqual(failed["emitted"], [])
        row = self.db.execute("SELECT count(*) FROM gemini_monitor_post WHERE url LIKE '%/20'").fetchone()
        self.assertEqual(row[0], 0)
        def bad_fetch(*args):
            raise ValueError("feed unavailable")
        failed_feed = run(self.db, fetch=bad_fetch, inspect=self.fx.inspect,
                          authors={AUTHOR: "official"}, now=1200)
        self.assertEqual(failed_feed["status"], "source_error")
        self.assertEqual(self.db.execute("SELECT value FROM gemini_monitor_meta WHERE key='last_success'").fetchone()[0], "50")

    def test_wrong_author_and_wrong_original_are_rejected_without_state_change(self):
        self.fx.add("2026-11-10", 10, 100, "Reset everyone's Gemini quota on Antigravity.")
        self.fx.originals[f"https://x.com/{AUTHOR}/status/10"]["publisher"] = "someoneelse"
        result = self.fx.run(self.db)
        self.assertEqual(result["status"], "source_error")
        self.assertEqual(self.db.execute("SELECT count(*) FROM gemini_monitor_post").fetchone()[0], 0)

    def test_newer_explicit_correction_is_emitted_and_preserved(self):
        correction_text = "Correction: not a reset for Gemini quota on Antigravity yet."
        self.fx.add("2026-11-10", 10, 100, "Reset everyone's Gemini quota on Antigravity.")
        self.fx.run(self.db)
        slug = "2026-11-10"
        root_url = f"https://x.com/{AUTHOR}/status/10"
        correction_url = self.fx.add_post(11, 200, correction_text)
        self.fx.details[slug] = detail(slug, (root_url, 100, "Reset everyone's Gemini quota on Antigravity."),
                                       [(correction_url, 200, correction_text)])
        emitted = self.fx.run(self.db, now=1100)["emitted"]
        self.assertEqual([row["assessment"] for row in emitted], ["corrected"])
        row = self.db.execute("SELECT correction_urls FROM gemini_monitor_story WHERE story_key=?", ("x10",)).fetchone()
        self.assertEqual(json.loads(row[0]), [correction_url])
        self.reopen()
        self.assertFalse(self.fx.run(self.db, now=1200)["emitted"])

    def test_activation_backfill_same_level_and_cli_failure_visibility(self):
        self.fx.add("2026-11-10", 10, 100, "Reset everyone's Gemini quota on Antigravity.")
        self.assertTrue(self.fx.run(self.db, now=150)["baseline"])
        # Detail/backfill discovered later but published before activation never alerts.
        self.fx.add("2026-11-01-old", 5, 90, "Reset everyone's Gemini quota on Antigravity.", first=True)
        self.assertFalse(self.fx.run(self.db, now=160)["emitted"])
        # A second same-level planned original updates state but does not create another send.
        self.fx.add("2026-11-20-promise", 20, 200, "Will issue a reset for Gemini quota on Antigravity after migration.")
        self.assertEqual(len(self.fx.run(self.db, now=210)["emitted"]), 1)
        reply_url=self.fx.add_post(21,205,"Will issue a reset for Gemini quota on Antigravity after migration.")
        self.fx.details["2026-11-20-promise"]=detail("2026-11-20-promise",(f"https://x.com/{AUTHOR}/status/20",200,"Will issue a reset for Gemini quota on Antigravity after migration."),[(reply_url,205,"Will issue a reset for Gemini quota on Antigravity after migration.")])
        self.assertFalse(self.fx.run(self.db, now=220)["emitted"])
        self.assertEqual(len(pending(self.db)), 1)

    def test_confirmed_language_rejects_hypothetical_cache_individual_and_unrelated_correction(self):
        cases=[("Would reset Gemini quota on Antigravity for all users if needed","hint"),("Cache reset for all users of Antigravity infrastructure","out_of_scope"),("Reset your Gemini quota on Antigravity automatically","out_of_scope")]
        for text,want in cases: self.assertEqual(__import__('assistant_cli.gemini_reset_monitor',fromlist=['classify_text']).classify_text(text)["classification"],want)
        self.assertEqual(__import__('assistant_cli.gemini_reset_monitor',fromlist=['classify_text']).classify_text('typo sorry',archive_reply=True)["classification"],'out_of_scope')

    def test_pause_vanish_return_no_downgrade_split_or_duplicate_confirmed(self):
        self.fx.add("seed", 1, 10, "A completely unrelated product update.")
        self.fx.run(self.db, now=50)
        promise="Will issue a reset for Gemini quota on Antigravity after migration."
        self.fx.add("2026-11-20-promise",20,200,promise)
        self.assertEqual(self.fx.run(self.db,now=210)["emitted"][0]["assessment"],"planned")
        link='<div>This reset delivers the promise posted on <a href="/resets/2026-11-20-promise/">Nov 20</a>.</div>'
        confirm="Reset everyone's Gemini quota on Antigravity."
        self.fx.add("2026-11-21",21,300,confirm,extra=link,first=True)
        up=self.fx.run(self.db,now=310)["emitted"]
        self.assertEqual([(x["story_key"],x["assessment"]) for x in up],[("x20","confirmed")])
        # Rolling window and archive edge pause: root detail vanishes, confirmation remains.
        saved=self.fx.details.pop("2026-11-20-promise")
        self.fx.order=[x for x in self.fx.order if x[0]!="2026-11-20-promise"]
        self.fx.details["2026-11-21"]=detail("2026-11-21",(f"https://x.com/{AUTHOR}/status/21",300,confirm))
        self.assertFalse(self.fx.run(self.db,now=320)["emitted"])
        row=self.db.execute("SELECT assessment FROM gemini_monitor_story WHERE story_key='x20'").fetchone()
        self.assertEqual(row[0],"confirmed")
        # Return of root/link does not split or repeat the same global source/assessment event.
        self.fx.details["2026-11-20-promise"]=saved;self.fx.order.append(("2026-11-20-promise",20))
        self.fx.details["2026-11-21"]=detail("2026-11-21",(f"https://x.com/{AUTHOR}/status/21",300,confirm),extra=link)
        self.assertFalse(self.fx.run(self.db,now=330)["emitted"])
        self.assertEqual([x["assessment"] for x in pending(self.db)],["planned","confirmed"])

    def test_required_false_positive_examples_are_out_of_scope(self):
        from assistant_cli.gemini_reset_monitor import classify_text
        for text in ("Antigravity quota grew; all users can reset the editor settings","If we run this script it will reset the editor"):
            self.assertEqual(classify_text(text)["classification"],"out_of_scope")


    def test_stored_winning_confirmation_survives_while_only_plan_is_visible(self):
        self.fx.add("seed", 1, 10, "A completely unrelated product update.")
        self.fx.run(self.db, now=50)
        promise = "Will issue a reset for Gemini quota on Antigravity after migration."
        self.fx.add("promise", 20, 200, promise)
        self.fx.run(self.db, now=210)
        link = '<div>This reset delivers the promise posted on <a href="/resets/promise/">the date</a>.</div>'
        self.fx.add("confirmed", 21, 300, "Reset everyone's Gemini quota on Antigravity.", extra=link)
        self.assertEqual([x["assessment"] for x in self.fx.run(self.db, now=310)["emitted"]], ["confirmed"])
        self.fx.order = [x for x in self.fx.order if x[0] != "confirmed"]
        self.reopen()
        self.assertFalse(self.fx.run(self.db, now=320)["emitted"])
        row = self.db.execute("SELECT assessment,detail_url FROM gemini_monitor_story WHERE story_key='x20'").fetchone()
        self.assertEqual(row, ("confirmed", "https://geminireset.com/resets/confirmed/"))


if __name__ == "__main__":
    unittest.main()
