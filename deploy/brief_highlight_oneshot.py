"""Run the opt-in public digest with a dedicated CLI account and a disposable report."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


def main(binary):
    with TemporaryDirectory(prefix="pa-report-") as tmp:
        cli = [sys.executable, "-B", "-m", "assistant_cli.public_brief", "--state-dir", tmp]
        completed = subprocess.run([*cli, "run", "--public", "--devin-binary", binary],
                                   capture_output=True, check=False)
        report = json.loads(completed.stdout)
        if completed.returncode not in (0, 2) or report["status"] not in ("ok", "partial"):
            raise ValueError("the public report was unavailable")
        lead = report["lead"]
        body = (Path(tmp) / "latest.md").read_text(encoding="utf-8")
        if lead["route"] == "no_evidence":
            assert lead["source"] is None and "今日要点" not in body
        else:
            assert lead["route"] in ("swe-2-high", "local_rules")
            heading, block, *_ = body.split("\n\n")
            assert heading.endswith("AI 早报（北京时间）") and block.startswith("今日要点\n")
            assert lead["source"] in block.splitlines() and body.splitlines().count(lead["source"]) == 1
        assert len(body.encode()) <= 3760
        checked = subprocess.run([*cli, "health"], capture_output=True)
        assert checked.returncode in (0, 2) and json.loads(checked.stdout)["status"] == report["status"]
        print(json.dumps({"day": report["report_date"], "status": report["status"], "lead": lead,
                          "report_bytes": len(body.encode())}, ensure_ascii=False))


if __name__ == "__main__":
    main(sys.argv[1])
