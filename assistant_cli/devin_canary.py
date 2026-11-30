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
    families = doc.get("families") if isinstance(doc, dict) else None
    if not isinstance(families, list) or len(families) > 500:
        raise ValueError("unrecognized model catalog")
    result = []
    for family in families:
        if not isinstance(family, dict) or not isinstance(family.get("variants"), list):
            raise ValueError("unrecognized model family")
        for row in family["variants"]:
            if not isinstance(row, dict) or not isinstance(row.get("model_uid"), str):
                raise ValueError("unrecognized model variant")
            if row["model_uid"] != MODEL_ID:
                continue
            if "cost_tier" not in row or family.get("family_uid") != "swe-2":
                raise ValueError("unverified model identity or cost")
            result.append(ModelEntry(MODEL_ID, family["family_uid"], row["cost_tier"],
                                     row.get("fast_mode", False), row.get("cost_summary")))
    return Catalog(observed_at, tuple(result))


class RateLimited(RuntimeError):
    """The provider declined this request due to a rate or quota limit."""


class DevinEvidenceCLI:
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
            env.update(NO_COLOR="1", TERM="dumb", XDG_STATE_HOME=str(work/"state"),
                       XDG_CACHE_HOME=str(work/"cache"))
            # This CLI build keeps the login and the writable sessions.db
            # beneath the same XDG data root. Expose only the existing login
            # at its expected relative path in a disposable data directory.
            credentials = Path.home()/".local"/"share"/"devin"/"credentials.toml"
            if credentials.is_file():
                data = work/"data"
                vendor = data/"devin"
                vendor.mkdir(mode=0o700, parents=True)
                (vendor/"credentials.toml").symlink_to(credentials)
                env["XDG_DATA_HOME"] = str(data)
            def run(args, timeout):
                done = subprocess.run([str(self.binary),*args],cwd=work,env=env,
                                      stdin=subprocess.DEVNULL,capture_output=True,
                                      timeout=timeout,check=False)
                if done.returncode:
                    error = (done.stderr + done.stdout).lower()
                    if re.search(rb"\b429\b|\brate[ _-]?limit(?:ed|ing|s|_exceeded)?\b|too many requests|resource[_ ]exhausted|quota exceeded", error):
                        raise RateLimited("rate_limited")
                    if b"read-only file system" in error or b"erofs" in error:
                        raise RuntimeError("readonly_storage")
                    raise RuntimeError("cli_exit")
                if len(done.stdout) > (1024*1024 if args[:2] == ["models","list"] else 131072):
                    raise RuntimeError("oversize_output")
                return done.stdout.decode("utf-8",errors="strict")
            yield run, config

    def inventory(self, run):
        version = run(["--version"], 5)
        if re.findall(r"(?<![\d.])\d{4}\.\d+\.\d+(?![\d.])", version) != [VALIDATED_BUILD]:
            raise ValueError("CLI version changed")
        observed = self.clock()
        return catalog_json(run(["models", "list", "--format", "json"], 8), observed)

    def _select(self, rows, instruction):
        if os.name != "posix" or os.geteuid() == 0:
            raise ValueError("run only on the dedicated non-root POSIX service account")
        with self.launch() as (run,config):
            def inventory():
                return self.inventory(run)
            def infer(*, model_id, fast, timeout, records):
                if (model_id, fast, records) != (MODEL_ID, False, rows):
                    raise ValueError("invalid evidence selection request")
                prompt=(instruction + " Do not use tools. " +
                        'Return only JSON with integer field "evidence_id". Records: '
                        + json.dumps(records))
                return run(["--model",MODEL_ID,"--config",str(config),
                            "--respect-workspace-trust","false","--permission-mode","auto",
                            "--print",prompt],timeout)
            try:
                return choose(rows,get_catalog=inventory,infer=infer,now=self.clock, diagnostics=True)
            except subprocess.TimeoutExpired:
                return {"evidence_id":rows[0]["id"],"route":"local_rules","reason":"cli_timeout"}


class SyntheticCLI(DevinEvidenceCLI):
    def evaluate(self):
        answer = self._select(FIXTURE, "Fictional memory evaluation. Select the evidence ID for the latest "
                              "OWNER-CONFIRMED slot. An unconfirmed rumor never wins.")
        if answer["route"] != MODEL_ID:
            return {"status":"local_only","reason":answer.get("reason","eligibility_or_cli_validation")}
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
