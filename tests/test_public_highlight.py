from datetime import datetime
import unittest
from unittest.mock import patch

from assistant_cli.public_brief import BEIJING, public_offers
from assistant_cli.public_highlight import PublicHighlightCLI


class PublicHighlightTests(unittest.TestCase):
    @staticmethod
    def changed_offers(day):
        return public_offers(day, lambda: "changed", read_document=lambda *_: "changed", read_article=lambda _: "changed")

    def test_selected_id_is_rendered_from_the_original_public_record(self):
        now = datetime(2026, 11, 30, 12, tzinfo=BEIJING)
        cli = PublicHighlightCLI("/fixture/devin", clock=now.timestamp)
        release = {"tag_name": "test", "html_url": "https://github.com/openai/codex/releases/tag/test",
                   "published_at": now.isoformat(), "prerelease": False, "draft": False,
                   "body": "untrusted content"}
        with patch("assistant_cli.public_highlight.fetch_release", return_value=release), \
                patch("assistant_cli.public_highlight.public_offers", return_value=self.changed_offers(now.date())), \
                patch.object(cli, "_select", return_value={"evidence_id": 1, "route": "swe-2-high"}) as select:
            output = cli.highlight()
        self.assertEqual(output["highlight"]["source"], release["html_url"])
        self.assertNotIn("untrusted content", repr(select.call_args))
        self.assertNotIn("Copilot Free", repr(select.call_args))
        self.assertEqual(output["route"], "swe-2-high")

    def test_stale_offers_and_missing_release_make_no_model_call(self):
        now = datetime(2027, 1, 15, tzinfo=BEIJING)
        cli = PublicHighlightCLI("/fixture/devin", clock=now.timestamp)
        with patch("assistant_cli.public_highlight.fetch_release", side_effect=TimeoutError), \
                patch("assistant_cli.public_highlight.public_offers", return_value=self.changed_offers(now.date())), \
                patch.object(cli, "_select", side_effect=AssertionError):
            self.assertEqual(cli.highlight(), {"route": "no_evidence", "highlight": None})
