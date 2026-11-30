"""Verify a committed, allowlisted source bundle on a separate VPS staging path."""

import argparse
from pathlib import Path
import re
import shlex
import subprocess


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
tar -xzf -
sh deploy/check-stage.sh
if [ "$3" = quota ]; then sh deploy/check-media-quota.sh; fi
if [ "$2" = public ]; then
    /usr/bin/python3 -B -m assistant_cli.public_brief --state-dir "$work" run --public
    /usr/bin/python3 -B -m assistant_cli.public_brief --state-dir "$work" health
    /usr/bin/python3 -B -m assistant_cli.knowledge_queue --db "$work/knowledge.sqlite" enqueue \
        stage-fixture codex-stable-release latest missing_source 1
    /usr/bin/python3 -B -m assistant_cli.knowledge_queue --db "$work/knowledge.sqlite" enqueue \
        stage-gemini gemini-cli-stable-release latest missing_source 1
    /usr/bin/python3 -B -m assistant_cli.knowledge_public --db "$work/knowledge.sqlite" review-all
    for product in codex gemini-cli; do
        case "$product" in
            codex) repo=openai/codex ;;
            gemini-cli) repo=google-gemini/gemini-cli ;;
        esac
        /usr/bin/python3 -B -m assistant_cli.knowledge_public --db "$work/knowledge.sqlite" --product "$product" show | \
            /usr/bin/python3 -c 'import json,sys; r=json.load(sys.stdin); c=r["citations"][0]; assert c["kind"]=="official" and c["url"]=="https://github.com/"+sys.argv[1]+"/releases/tag/"+r["tag"]; print(c["url"])' "$repo"
        XDG_STATE_HOME="$work" /usr/bin/python3 -B -m assistant_cli.turn_preview fixture releases 'version' \
            --intent factual --asks-no-search --lookup-release "$product" --knowledge-db "$work/knowledge.sqlite" | \
            /usr/bin/python3 -c 'import json,sys; r=json.load(sys.stdin); assert not r["plan"]["search"] and r["previous_public_check"]["citations"][0]["url"].startswith("https://github.com/"+sys.argv[1]+"/releases/tag/")' "$repo"
    done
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
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.@-]*", args.target):
        parser.error("expected an SSH alias or user@host")
    revision, archive = bundle()
    ssh = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "ConnectTimeout=10"]
    if args.identity:
        ssh.extend(["-o", "IdentitiesOnly=yes", "-i", str(args.identity)])
    remote = shlex.join(["sh", "-c", REMOTE, "stage", revision,
                         "public" if args.verify_public else "fixture",
                         "quota" if args.verify_media_quota else "skip"])
    return subprocess.run([*ssh, args.target, remote], input=archive).returncode


if __name__ == "__main__":
    raise SystemExit(main())
