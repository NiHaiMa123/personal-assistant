"""Verify a committed, allowlisted source bundle on a separate VPS staging path."""

import argparse
from pathlib import Path
import re
import shlex
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "deploy/stage-files.txt"
REMOTE = """
set -eu
umask 077
base="$HOME/pa-staging"
test ! -L "$base"
mkdir -p "$base"
release="$base/$1"
stage=$(mktemp -d "$base/.verify.XXXXXXXX")
work=$(mktemp -d /tmp/pa-public.XXXXXXXX)
cleanup() { rm -rf -- "$stage" "$work"; }
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
cd "$stage"
families=AF_UNIX
timeout=30s
if [ "$4" = caption-handoff ]; then
    head -c "$7" | tar -xzf -
else
    tar -xzf -
fi
case "$4" in
    owner-agent) sh deploy/enable-owner-agent.sh "$1"; exit 0 ;;
    qq-model) sh deploy/enable-qq-chat.sh "$1" model-only; exit 0 ;;
    location-pairing)
        cp -R assistant_cli deploy "$work/"
        sudo -n systemd-run --quiet --wait --pipe --collect --service-type=oneshot \
            -p "User=$(id -un)" -p PrivateNetwork=yes -p PrivateTmp=yes -p ProtectSystem=strict \
            -p "TemporaryFileSystem=$HOME:rw,nosuid,nodev,noexec,size=8M,mode=0700,uid=$(id -u),gid=$(id -g)" \
            -p "BindReadOnlyPaths=$work:/tmp/pa-location-code" -p WorkingDirectory=/tmp/pa-location-code \
            -p NoNewPrivileges=yes -p TimeoutStartSec=50s -p UMask=0077 \
            /usr/bin/env -i PATH=/usr/bin:/bin HOME="$HOME" LANG=C.UTF-8 \
            /usr/bin/python3 -B -m deploy.location_pairing_oneshot
        printf 'VPS location pairing oneshot passed for %s\n' "$1"
        exit 0 ;;
    brief-highlight)
        test "$(id -u "$5")" != 0
        modelhome=$(getent passwd "$5" | cut -d: -f6)
        test -n "$modelhome"
        install -d -m 0755 "$work/code" "$work/code/assistant_cli" "$work/code/deploy"
        install -m 0444 assistant_cli/*.py "$work/code/assistant_cli/"
        install -m 0444 deploy/brief_highlight_oneshot.py "$work/code/deploy/"
        sudo -n systemd-run --quiet --wait --pipe --collect --service-type=oneshot \
            -p "User=$5" -p "BindReadOnlyPaths=$work/code:/tmp/pa-brief-code" \
            -p WorkingDirectory=/tmp/pa-brief-code -p PrivateTmp=yes -p ProtectSystem=strict \
            -p NoNewPrivileges=yes -p TimeoutStartSec=100s -p UMask=0077 \
            /usr/bin/env -i PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 HOME="$modelhome" \
            USER="$5" LOGNAME="$5" /usr/bin/python3 -B -m deploy.brief_highlight_oneshot "$6"
        printf 'VPS public brief oneshot passed for %s\n' "$1"
        exit 0 ;;
    media-captions)
        if ! command -v ffmpeg >/dev/null; then
            /usr/bin/python3 -B deploy/fixture_ffmpeg.py "$work/ffmpeg"
            export PA_FFMPEG="$work/ffmpeg"
        fi
        sh deploy/run-media-sandbox.sh fixture
        printf 'VPS media captions oneshot passed for %s\n' "$1"
        exit 0 ;;
    caption-handoff) drill=deploy.caption_handoff_oneshot ;;
    bilibili-subtitle) drill=deploy.bilibili_subtitle_oneshot ;;
    bilibili-caption-queue) drill=deploy.bilibili_caption_queue_oneshot ;;
    follow-delivery) drill=deploy.follow_delivery_oneshot ;;
    abcd-memory) drill=deploy.abcd_memory_oneshot ;;
    continuity-slice1) drill=deploy.continuity_slice1_oneshot ; timeout=590s ;;
    continuity-slice2) drill=deploy.continuity_slice2_oneshot ; timeout=590s ;;
    continuity-slice3) drill=deploy.continuity_slice3_oneshot ; timeout=590s ;;
    continuity-slice4) drill=deploy.continuity_slice4_oneshot ; timeout=590s ;;
    devin-session) drill=deploy.devin_session_oneshot ;;
    qq-dialogue) drill=deploy.qq_dialogue_oneshot ;;
    profile-dialogue) drill=deploy.profile_dialogue_oneshot ;;
    reset-thread) drill=deploy.reset_thread_oneshot ;;
    history-review) drill=deploy.history_review_oneshot ;;
    history-autoreview) drill=deploy.history_autoreview_oneshot ;;
    history-single-intake) drill=deploy.history_single_intake_oneshot ;;
    gemini-reset-monitor) drill=deploy.gemini_reset_monitor_oneshot ;;
    goal-checkpoint) drill=deploy.goal_checkpoint_oneshot ;;
    backup-archive) drill=deploy.backup_archive_oneshot ;;
    task-intake) drill=deploy.task_intake_oneshot ;;
    plan-terms) drill=deploy.terms_oneshot ;;
    public-plan-dialogue) drill=deploy.public_plan_dialogue_oneshot
        families="AF_UNIX AF_INET AF_INET6"; timeout=75s ;;
    public-search) drill=deploy.public_search_oneshot ;;
    phone-location) drill=deploy.phone_location_oneshot ;;
    full) drill= ;;
    *) exit 2 ;;
esac
if [ -n "$drill" ]; then
    systemd-run --user --quiet --wait --pipe --collect --service-type=oneshot \
        --working-directory="$stage" --property=NoNewPrivileges=yes \
        --property="RestrictAddressFamilies=$families" --property="TimeoutStartSec=$timeout" \
        /usr/bin/env -i PATH=/usr/bin:/bin HOME="$work" TMPDIR="$work" LANG=C.UTF-8 PA_STAGE_REVISION="$1" \
        /usr/bin/python3 -B -m "$drill"
    printf 'VPS oneshot passed for %s\n' "$1"
    if [ "${8:-}" = activate-qq ]; then sh deploy/enable-qq-dialogue.sh "$1"; fi
    if [ "${8:-}" = activate-chat ]; then
        sh deploy/enable-qq-chat.sh "$1"
        sh deploy/enable-qq-knowledge.sh "$1"
    fi
    exit 0
fi
sh deploy/check-stage.sh
if [ "$3" = quota ]; then sh deploy/check-media-quota.sh; fi
if [ "$2" = public ]; then
    /usr/bin/python3 -B -m assistant_cli.public_brief --state-dir "$work" run --public > "$work/run.json"
    cat "$work/run.json"
    /usr/bin/python3 -B -m assistant_cli.public_brief --state-dir "$work" health
    /usr/bin/python3 -B - "$work" <<'PY'
import json, sys
from datetime import date
from pathlib import Path
from assistant_cli.public_brief import OFFERS
state = Path(sys.argv[1])
body = (state / "latest.md").read_text()
report = json.loads((state / "run.json").read_bytes())
today = date.fromisoformat(report["report_date"])
checks = {r["source"]: r["status"] for r in report["offer_source_checks"]}
assert set(checks) == {o.url for o in OFFERS}
for o in OFFERS:
    status = checks[o.url]
    visible = o.ends is None or today <= o.ends
    assert status in ("matched", "changed", "unavailable")
    assert (o.url in body.splitlines()) == visible
    assert (o.benefit in body) == (visible and status == "matched")
    assert (o.url in {r["source"] for r in report["offers_to_review"]}) == (visible and status != "matched")
assert len(body.encode()) <= 3760
print("published offer checks passed for all five offers")
PY
    sh deploy/check-public-knowledge.sh
    sh deploy/check-public-resets.sh
fi
cd "$base"
test ! -L "$release"
mv -Tn -- "$stage" "$release"
if [ -d "$stage" ]; then diff -qr -- "$stage" "$release"; fi
printf 'Verified staging release %s\n' "$1"
"""


def bundle():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT)
    rev = git("rev-parse", "HEAD").decode().strip()
    if not re.fullmatch("[0-9a-f]{40}", rev):
        raise ValueError("expected a full commit ID")
    paths = git("show", f"{rev}:{MANIFEST}").decode().splitlines()
    for path in paths:
        if not re.fullmatch(r"[a-zA-Z0-9_./-]+", path) or any(
                part in ("", ".", "..") or part.startswith(".") for part in path.split("/")):
            raise ValueError("invalid staging manifest")
    entries = git("ls-tree", "-r", "-z", rev, "--", *paths).decode().split("\0")
    files = set()
    for entry in filter(None, entries):
        metadata, path = entry.split("\t", 1)
        if metadata.split()[:2] not in (["100644", "blob"], ["100755", "blob"]):
            raise ValueError("staging files must be regular files")
        files.add(path)
    if not paths or files != set(paths):
        raise ValueError("staging manifest must name existing individual files")
    return rev, git("archive", "--format=tar.gz", rev, "--", *paths)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", help="SSH alias or user@host")
    parser.add_argument("--identity", type=Path)
    parser.add_argument("--verify-public", action="store_true", help="also test the fixed public release API")
    parser.add_argument("--verify-media-quota", action="store_true", help="exercise a transient isolated 8 MiB filesystem")
    parser.add_argument("--oneshot", choices=("brief-highlight", "qq-dialogue", "devin-session", "profile-dialogue", "reset-thread", "history-review", "history-autoreview", "history-single-intake", "gemini-reset-monitor", "goal-checkpoint", "backup-archive", "task-intake", "plan-terms", "public-plan-dialogue", "public-search", "phone-location", "location-pairing", "media-captions", "caption-handoff", "bilibili-subtitle", "bilibili-caption-queue", "follow-delivery", "abcd-memory"), help="run just one transient service from the committed bundle")
    parser.add_argument("--update-qq-model", action="store_true", help="update the running model service only")
    parser.add_argument("--activate-owner-agent", action="store_true", help="start the project-backed native agent and connect QQ")
    parser.add_argument("--model-user", help="existing dedicated nonroot VPS account for the public highlight")
    parser.add_argument("--activate-qq-dialogue", action="store_true",
                        help="activate the owner dialogue hook after its oneshot and verify the QQ gateway")
    parser.add_argument("--model-binary", help="absolute VPS Devin CLI path for the public highlight")
    parser.add_argument("--activate-qq-chat", action="store_true",
                        help="activate model-backed owner chat after a live two-turn probe")
    args = parser.parse_args(argv)
    if args.activate_owner_agent and (args.oneshot or args.update_qq_model or args.verify_public or args.verify_media_quota):
        parser.error("choose the owner agent activation or another deployment")
    if args.update_qq_model and (args.oneshot or args.verify_public or args.verify_media_quota):
        parser.error("choose the model update or staging checks")
    if (args.activate_qq_dialogue or args.activate_qq_chat) and args.oneshot != "qq-dialogue":
        parser.error("live QQ activation requires --oneshot qq-dialogue")
    if args.oneshot and (args.verify_public or args.verify_media_quota):
        parser.error("choose either one oneshot or the full staging checks")
    if args.oneshot == "brief-highlight":
        if (not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", args.model_user or "")
                or not re.fullmatch(r"/[a-zA-Z0-9_./-]+", args.model_binary or "")):
            parser.error("brief-highlight requires --model-user and an absolute --model-binary")
    elif args.model_user or args.model_binary:
        parser.error("model options apply to --oneshot brief-highlight")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.@-]*", args.target):
        parser.error("expected an SSH alias or user@host")
    revision, archive = bundle()
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "ConnectTimeout=10"]
    if args.identity:
        ssh.extend(["-o", "IdentitiesOnly=yes", "-i", str(args.identity)])
    remote = shlex.join(["sh", "-c", REMOTE, "stage", revision,
                         "public" if args.verify_public else "fixture",
                         "quota" if args.verify_media_quota else "skip", "owner-agent" if args.activate_owner_agent else
                         "qq-model" if args.update_qq_model else args.oneshot or "full",
                         args.model_user or "", args.model_binary or "", str(len(archive)),
                         "activate-chat" if args.activate_qq_chat else
                         "activate-qq" if args.activate_qq_dialogue else "stage"])
    if args.oneshot == "caption-handoff":
        sys.path.insert(0, str(ROOT))
        from deploy.caption_handoff_oneshot import send_fixture
        return send_fixture([*ssh, args.target, remote], archive)
    return subprocess.run([*ssh, args.target, remote], input=archive).returncode


if __name__ == "__main__":
    raise SystemExit(main())
