"""Select a sourced public digest highlight under the existing SWE-2 cost guard."""

import argparse
from datetime import datetime, timedelta
from http.client import HTTPException
import json
from pathlib import Path

from .devin_canary import DevinEvidenceCLI
from .public_brief import BEIJING, OFFERS, fetch_release, release_evidence


class PublicHighlightCLI(DevinEvidenceCLI):
    def highlight(self):
        """The only inputs are the fixed public release endpoint and reviewed public offers."""
        now = datetime.fromtimestamp(self.clock(), BEIJING)
        today = now.date()
        rows = []
        try:
            tag, url, published = release_evidence(fetch_release(), now)
            if now - published <= timedelta(days=7):
                rows.append({"id": 1, "text": f"Codex 稳定版 {tag} 已发布。",
                             "date": published.astimezone(BEIJING).date().isoformat(), "source": url})
        except (ValueError, OSError, HTTPException):
            pass
        for i, offer in enumerate(OFFERS, 2):
            if timedelta(0) <= today - offer.checked <= timedelta(days=7) and (
                    offer.ends is None or today <= offer.ends):
                rows.append({"id": i, "text": f"{offer.plan}：{offer.benefit}。{offer.conditions}。",
                             "region": offer.region, "deadline": str(offer.ends or "未核实"),
                             "date": offer.checked.isoformat(), "source": offer.url})
        if not rows:
            return {"route": "no_evidence", "highlight": None}
        result = self._select(tuple(rows), "Pick one public item for the daily AI brief. Prioritize a "
            "recent stable release or a verified time-limited benefit over a standing offer. "
            "Dates on offers indicate when the terms were checked. Never infer personal eligibility.")
        selected = next(row for row in rows if row["id"] == result["evidence_id"])
        return {"route": result["route"], "highlight": selected}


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
