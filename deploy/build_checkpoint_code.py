"""Build the small versioned checkpoint launcher/code directory for review or staging."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil

FILES = {
    "checkpoint_launcher.py": "deploy/checkpoint_launcher.py",
    "watch.py": "deploy/project_goal_watch.py",
    "pythonlib/assistant_cli/__init__.py": "assistant_cli/__init__.py",
    "pythonlib/assistant_cli/checkpoint_exec.py": "assistant_cli/checkpoint_exec.py",
    "pythonlib/assistant_cli/goal_checkpoint.py": "assistant_cli/goal_checkpoint.py",
    "pythonlib/assistant_cli/project_control.py": "assistant_cli/project_control.py",
    "pythonlib/assistant_cli/project_requests.py": "assistant_cli/project_requests.py",
}


def digest(path):
    value = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            value.update(block)
    return value.hexdigest()


def build(source, output, *, require_root_owner=False):
    source = Path(source)
    output = Path(output)
    if output.exists() or output.is_symlink():
        raise ValueError("checkpoint code output must be a new versioned directory")
    output.mkdir(mode=0o755, parents=True)
    try:
        for relative, original in FILES.items():
            target = output / relative
            target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            shutil.copyfile(source / original, target)
            target.chmod(0o444)
        manifest = {"format": "pa-goal-checkpoint-code/v1",
                    "require_root_owner": bool(require_root_owner),
                    "files": {relative: digest(output / relative) for relative in FILES}}
        target = output / "checkpoint-manifest.json"
        target.write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")), encoding="utf-8")
        target.chmod(0o444)
    except Exception:
        shutil.rmtree(output, ignore_errors=True)
        raise
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--require-root-owner", action="store_true", help="mark the layout to refuse execution unless root-owned")
    args = parser.parse_args(argv)
    build(args.source, args.output, require_root_owner=args.require_root_owner)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
