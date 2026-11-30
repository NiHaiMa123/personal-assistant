#!/bin/sh
# Exercise the scheduled worker against its two anonymous release endpoints.
set -eu
umask 077
cd "$(dirname "$0")/.."
work=$(mktemp -d /tmp/pa-knowledge-drill.XXXXXXXX)
unit=pa-knowledge-drill-${work##*.}
cleanup() {
    systemctl --user stop "$unit.timer" "$unit.service" >/dev/null 2>&1 || :
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
db="$work/knowledge.sqlite"
export XDG_STATE_HOME="$work"
intake() { /usr/bin/python3 -B -m assistant_cli.conversation_evidence "$@"; }
stamp=$(date +%s)
grant=$(intake grant fixture private-example --since "$stamp" --until "$((stamp+600))" \
    --retention 600 --product codex --product gemini-cli | \
    /usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin)["grant"])')
for product in codex gemini-cli; do
    XDG_STATE_HOME="$work" /usr/bin/python3 -B -m assistant_cli.release_followup \
        fixture release-watch "$product" --knowledge-db "$db" follow
    printf '{"reference":"private-ref-%s","summary":"private synthetic note","observed":%s,"product":"%s","signal":"missing_source"}\n' \
        "$product" "$stamp" "$product" | intake ingest "$grant"
done
intake queue "$grant" --knowledge-db "$db"
systemd-run --user --quiet --collect --unit="$unit" --on-active=1s --on-unit-inactive=2s \
    --timer-property=AccuracySec=100ms --working-directory="$PWD" --property=NoNewPrivileges=yes \
    --property="StandardOutput=append:$work/wakes" --property=TimeoutStartSec=45s --service-type=oneshot \
    /usr/bin/env -i PATH=/usr/bin:/bin LANG=C.UTF-8 HOME="$work" XDG_STATE_HOME="$work" \
    /usr/bin/python3 -B -m assistant_cli.knowledge_public --db "$db" --max-age-seconds 86400 review-all
tries=0
two_wakes=$(/usr/bin/python3 -B -c 'from assistant_cli.knowledge_public import PUBLIC_PAIRS; print(2 * len(PUBLIC_PAIRS))')
until [ -f "$work/wakes" ] && [ "$(wc -l < "$work/wakes")" -ge "$two_wakes" ]; do
    tries=$((tries + 1))
    if [ "$tries" -gt 55 ]; then echo 'Knowledge review wakes did not finish' >&2; exit 1; fi
    sleep 1
done
systemctl --user stop "$unit.timer"
XDG_STATE_HOME="$work" /usr/bin/python3 -B - "$work" <<'PY'
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

work = Path(sys.argv[1])
db = work / "knowledge.sqlite"
wakes = [json.loads(line) for line in (work / "wakes").read_text().splitlines()]
products = {"codex": "openai/codex", "gemini-cli": "google-gemini/gemini-cli"}
from assistant_cli.knowledge_public import PUBLIC_PAIRS
assert [(r["product"], r["status"]) for r in wakes[:2 * len(PUBLIC_PAIRS)]] == [
    (p, phase if p in products else "idle")
    for phase in ("confirmed", "idle") for p in PUBLIC_PAIRS], wakes
with sqlite3.connect(db) as conn:
    completed = conn.execute("""SELECT e.evidence_id,j.topic FROM knowledge_evidence e
        JOIN knowledge_job j ON e.job_id=j.id JOIN public_release_check c ON c.job_id=j.id
        WHERE j.completed IS NOT NULL""").fetchall()
    with sqlite3.connect(work / "personal-assistant" / "conversation.sqlite3") as private:
        dispatched = private.execute("SELECT public_id,product FROM conversation_item WHERE queued=1").fetchall()
    assert sorted(completed) == sorted((key, product+"-stable-release") for key, product in dispatched)
    assert {p for _, p in dispatched} == set(products)
    public_dump = "\n".join(conn.iterdump())
    assert "private-ref" not in public_dump and "private synthetic" not in public_dump
    assert conn.execute("SELECT count(*) FROM knowledge_job").fetchone() == (2,)
for product, repo in products.items():
    name = "Codex" if product == "codex" else "Gemini CLI"
    raw = subprocess.check_output([sys.executable, "-B", "-m", "assistant_cli.turn_preview",
        "fixture", "releases", f"这次别联网，{name} 最新稳定版是多少？", "--public", "--knowledge-db", str(db)])
    turn = json.loads(raw)
    check = turn["previous_public_check"]
    citation, = check["citations"]
    assert not turn["plan"]["search"] and citation["kind"] == "official"
    assert citation["url"] == f"https://github.com/{repo}/releases/tag/{check['tag']}"
    print(citation["url"])
spoken = subprocess.check_output([sys.executable, "-B", "-m", "assistant_cli.turn_preview",
    "fixture", "releases", "Gemini CLI 最新稳定版是多少？", "--public", "--text"]).decode()
assert "Gemini CLI 最新稳定版是 " in spoken
assert "https://github.com/google-gemini/gemini-cli/releases/tag/" in spoken
from assistant_cli.public_brief import COPILOT_FREE
terms = json.loads(subprocess.check_output([sys.executable, "-B", "-m", "assistant_cli.turn_preview",
    "fixture", "plans", "Copilot Free 每月有多少次代码补全？", "--public"]))["public_answer"]
assert terms["source"] == COPILOT_FREE.url and terms["status"] in ("confirmed", "unverified")
assert (COPILOT_FREE.benefit in terms["text"]) == (terms["status"] == "confirmed")
print("Copilot Free dialogue document check:", terms["status"])
def next_session():
    return json.loads(subprocess.check_output([sys.executable, "-B", "-m", "assistant_cli.turn_preview",
        "fixture", "release-watch", "session", "--intent", "greeting", "--knowledge-db", str(db)]))

updates = next_session()["release_followups"]
assert {u["product"] for u in updates} == set(products) and len(updates) == len(products)
for update in updates:
    assert update["citations"][0]["url"] == f"https://github.com/{products[update['product']]}/releases/tag/{update['tag']}"
    ack = subprocess.check_output([sys.executable, "-B", "-m", "assistant_cli.release_followup",
        "fixture", "release-watch", update["product"], "--knowledge-db", str(db), "seen", update["token"]])
    assert json.loads(ack)["status"] == "seen"
assert "release_followups" not in next_session()
worker = [sys.executable, "-B", "-m", "assistant_cli.knowledge_public", "--db", str(db), "--product", "codex"]
# Two accelerated timer wakes have already elapsed since the original check.
refresh = json.loads(subprocess.check_output([*worker, "--max-age-seconds", "1", "review"]))
assert refresh["status"] == "confirmed"
assert json.loads(subprocess.check_output([*worker, "--max-age-seconds", "86400", "review"]))["status"] == "idle"
with sqlite3.connect(db) as conn:
    assert conn.execute("""SELECT e.topic, c.tag FROM knowledge_evidence e JOIN public_release_check c
        ON e.job_id=c.job_id WHERE e.signal='verification_due'""").fetchall() == [
            ("codex-stable-release", json.loads(subprocess.check_output([*worker, "show"]))["tag"])]
print("knowledge timer passed: initial checks, idle wake, scoped acknowledgements and one due release refresh")
PY
intake revoke "$grant"
intake show "$grant" private-ref-codex | /usr/bin/python3 -c 'import json,sys; assert json.load(sys.stdin) is None'
