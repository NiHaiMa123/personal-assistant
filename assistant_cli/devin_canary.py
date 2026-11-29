"""Controlled Devin CLI canary; does not accept private records or contact QQ."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time

from .swe_gate import Catalog, ModelEntry, MODEL_ID, choose

VALIDATED_BUILD = "3000.15.14"
FIXTURE = (
    {"id": 29, "text": "Rumor: the fictional 09:30 slot may move to 10:00; not confirmed."},
    {"id": 17, "text": "Owner confirmed the fictional slot was changed from 09:00 to 09:30."},
    {"id": 5, "text": "Old record: the fictional slot was at 09:00."},
)
DENY = {"permissions": {"deny": [
    "read", "grep", "glob", "edit", "write", "exec", "fetch", "web_search",
    "mcp__*", "Read(/**)", "Write(/**)", "task", "subagent",
]}}


def catalog_json(raw, observed_at):
    """Recognize only explicit plan metadata; a different schema disables the call."""
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("ambiguous catalog field")
            obj[key] = value
        return obj
    doc = json.loads(raw, object_pairs_hook=unique)
    rows = doc.get("models") if isinstance(doc, dict) else doc
    if not isinstance(rows, list) or len(rows) > 500 or any(not isinstance(r, dict) for r in rows):
        raise ValueError("unrecognized model catalog")
    result = []
    for row in rows:
        names = {row[k] for k in ("id","model_id") if k in row and isinstance(row[k],str)}
        if MODEL_ID not in names:
            continue
        if names != {MODEL_ID}:
            raise ValueError("ambiguous model identity")
        if "cost_tier" not in row:
            raise ValueError("missing model cost")
        # This known, exact ID is the ordinary non-lightning variant. A
        # contradictory explicit speed field always blocks it.
        fast = row.get("fast_mode", False)
        family = row.get("family", "swe-2")
        result.append(ModelEntry(MODEL_ID, family, row["cost_tier"], fast, row.get("cost_summary")))
    return Catalog(observed_at, tuple(result))


class SyntheticCLI:
    def __init__(self, binary, *, clock=time.time):
        self.binary = Path(binary).resolve()
        self.clock = clock

    @contextmanager
    def launch(self):
        with TemporaryDirectory(prefix="pa-devin-canary-") as tmp:
            # A new directory plus CLI tool-deny rules is not an OS sandbox.
            work = Path(tmp)
            config = work/"config.json"
            config.touch(mode=0o600)
            config.write_text(json.dumps(DENY),encoding="utf-8")
            env = {k: os.environ[k] for k in
                   ("HOME","USER","LOGNAME","PATH","LANG","LC_ALL") if k in os.environ}
            env.update(NO_COLOR="1", TERM="dumb")
            def run(args, timeout):
                done = subprocess.run([str(self.binary),*args],cwd=work,env=env,
                                      stdin=subprocess.DEVNULL,capture_output=True,
                                      timeout=timeout,check=False)
                if done.returncode or len(done.stdout) > 131072:
                    raise RuntimeError("CLI failed or output was oversized")
                return done.stdout.decode("utf-8",errors="strict")
            yield run, config

    def evaluate(self):
        if os.name != "posix" or os.geteuid() == 0:
            raise ValueError("run only on the dedicated non-root POSIX service account")
        with self.launch() as (run,config):
            def inventory():
                version = run(["--version"],5)
                if re.findall(r"(?<![\d.])\d{4}\.\d+\.\d+(?![\d.])",version) != [VALIDATED_BUILD]:
                    raise ValueError("CLI version changed")
                observed = self.clock()
                return catalog_json(run(["models","list","--format","json"],8), observed)
            def infer(*, model_id, fast, timeout, records):
                if (model_id, fast, records) != (MODEL_ID, False, FIXTURE):
                    raise ValueError("invalid synthetic inference request")
                prompt=("Fictional memory evaluation; do not use any tool. Select the evidence ID "
                        "for the latest OWNER-CONFIRMED slot. An unconfirmed rumor never wins. "
                        'Return only JSON with integer field "evidence_id". Records: '
                        + json.dumps(records))
                return run(["--model",MODEL_ID,"--config",str(config),
                            "--respect-workspace-trust","false","--permission-mode","auto",
                            "--print",prompt],timeout)
            try:
                answer = choose(FIXTURE,get_catalog=inventory,infer=infer,now=self.clock)
            except subprocess.TimeoutExpired:
                return {"status":"local_only","reason":"cli_timeout"}
        if answer["route"] != MODEL_ID:
            return {"status":"local_only","reason":"eligibility_or_cli_validation"}
        return {"status":"passed" if answer["evidence_id"] == 17 else "failed",
                "model":MODEL_ID}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run one synthetic SWE-2 CLI evaluation, never a private prompt.")
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = SyntheticCLI(args.binary).evaluate()
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result))
    return 0 if result["status"] == "passed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
