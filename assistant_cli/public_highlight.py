"""Select a sourced public digest highlight under the existing SWE-2 cost guard."""

import argparse
from datetime import date, datetime, timedelta
from http.client import HTTPException
import json
from pathlib import Path

from .devin_canary import DevinEvidenceCLI
from .public_brief import BEIJING, fetch_release, public_offers, release_evidence


class PublicHighlightCLI(DevinEvidenceCLI):
    def highlight(self):
        """The only inputs are the fixed public release endpoint and reviewed public offers."""
        now = datetime.fromtimestamp(self.clock(), BEIJING)
        try:
            release = release_evidence(fetch_release(), now)
        except (ValueError, OSError, HTTPException):
            release = None
        return self.select_verified(now, release, public_offers(now.date()))

    def select_verified(self, now, release, offers):
        today = now.date()
        rows = []
        if release is not None:
            tag, url, published = release
            if now - published <= timedelta(days=7):
                rows.append({"id": 1, "text": f"Codex 稳定版 {tag} 已发布。",
                             "date": published.astimezone(BEIJING).date().isoformat(), "source": url})
        for i, offer in sorted(enumerate(offers, 2), key=lambda item: item[1].ends or date.max):
            if offer.source_status == "matched" and offer.status(today) == "current":
                rows.append({"id": i, "text": f"{offer.plan}：{offer.benefit}。{offer.conditions}。",
                             "region": offer.region, "deadline": str(offer.ends or "未核实"),
                             "date": offer.checked.isoformat(), "source": offer.url})
        if not rows:
            return {"route": "no_evidence", "highlight": None}
        try:
            result = self._select(tuple(rows), "Pick one public item for the daily AI brief. Prioritize a "
                "recent stable release or a verified time-limited benefit over a standing offer. "
                "Dates on offers indicate when the terms were checked. Never infer personal eligibility.")
        except (OSError, ValueError):
            result = {"route": "local_rules", "evidence_id": rows[0]["id"]}
        selected = next(row for row in rows if row["id"] == result["evidence_id"])
        return {"route": result["route"], "highlight": selected,
                **({"reason": result["reason"]} if "reason" in result else {})}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        result = PublicHighlightCLI(args.binary).highlight()
    except (OSError, ValueError):
        parser.exit(2, "public highlight unavailable\n")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
