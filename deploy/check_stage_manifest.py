"""Validate that the staged release manifest is complete enough for core deployment."""
import argparse
import ast
from pathlib import Path
import re
import sys

LOCAL_ROOTS = {"assistant_cli", "deploy"}
REQUIRED_CORE = {
    "README.md",
    "agent/assistant.md",
    "agent/brain.toml",
    "agent/skills/memory-and-profile/SKILL.md",
    "agent/skills/reminders-and-schedules/SKILL.md",
    "agent/skills/brief-and-offers/SKILL.md",
    "agent/skills/knowledge-and-search/SKILL.md",
    "agent/skills/resets-and-subtitles/SKILL.md",
    "agent/skills/file-delivery-and-workspace/SKILL.md",
    "agent/skills/project-goal-and-ops/SKILL.md",
    "assistant_cli/__init__.py",
    "assistant_cli/agent_runtime.py",
    "assistant_cli/qq_chat.py",
    "assistant_cli/qq_delivery.py",
    "assistant_cli/qq_memory.py",
    "deploy/deploy-core-release.sh",
    "deploy/prepare_qq_entry.py",
    "deploy/stage-files.txt",
    "deploy/systemd/pa-owner-agent.service",
    "deploy/systemd/pa-qq-chat.service",
    "deploy/systemd/pa-qq-delivery.service",
}
PATH_RE = re.compile(r"[a-zA-Z0-9_./-]+")


class ManifestError(ValueError):
    pass


def valid_path(path):
    return bool(PATH_RE.fullmatch(path)) and not any(
        part in ("", ".", "..") or part.startswith(".") for part in path.split("/"))


def load_manifest(root):
    manifest_path = root / "deploy/stage-files.txt"
    try:
        lines = manifest_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ManifestError(f"cannot read deploy/stage-files.txt: {exc}") from exc
    entries = []
    errors = []
    seen = set()
    for number, raw in enumerate(lines, 1):
        path = raw.strip()
        if not path:
            continue
        if not valid_path(path):
            errors.append(f"line {number}: invalid path {path!r}")
            continue
        if path in seen:
            errors.append(f"line {number}: duplicate path {path}")
            continue
        seen.add(path)
        full = root / path
        if not full.is_file() or full.is_symlink():
            errors.append(f"line {number}: missing regular file {path}")
            continue
        entries.append(path)
    missing_core = sorted(REQUIRED_CORE - seen)
    if missing_core:
        errors.append("missing required core files: " + ", ".join(missing_core))
    if errors:
        raise ManifestError("; ".join(errors))
    return entries


def module_file(root, module):
    parts = module.split(".")
    if len(parts) < 2:
        return None
    base = Path(*parts)
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if (root / candidate).is_file():
            return str(candidate)
    return "missing"


def local_module_name(path, node):
    parts = list(Path(path).parent.parts)
    if node.level:
        if node.level - 1 > len(parts):
            return []
        if node.level > 1:
            parts = parts[:1 - node.level]
        if node.module:
            parts.extend(node.module.split("."))
        elif parts and parts[0] in LOCAL_ROOTS:
            return [".".join([*parts, alias.name]) for alias in node.names]
    elif node.module:
        parts = node.module.split(".")
    else:
        return []
    if parts and parts[0] in LOCAL_ROOTS:
        return [".".join(parts)]
    return []


def imports_in(root, path):
    try:
        tree = ast.parse((root / path).read_bytes(), filename=path)
    except (OSError, SyntaxError) as exc:
        raise ManifestError(f"cannot parse {path}: {exc}") from exc
    modules = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names
                           if alias.name.split(".")[0] in LOCAL_ROOTS and "." in alias.name)
        elif isinstance(node, ast.ImportFrom):
            modules.extend(local_module_name(path, node))
            if node.level == 0 and node.module in LOCAL_ROOTS:
                for alias in node.names:
                    submodule = node.module + "." + alias.name
                    if module_file(root, submodule) not in (None, "missing"):
                        modules.append(submodule)
        elif isinstance(node, ast.Call):
            func = node.func
            dynamic = False
            if isinstance(func, ast.Attribute) and func.attr == "import_module":
                dynamic = True
            elif isinstance(func, ast.Name) and func.id == "__import__":
                dynamic = True
            if dynamic and node.args and isinstance(node.args[0], ast.Constant) \
                    and isinstance(node.args[0].value, str):
                module = node.args[0].value
                if module.split(".")[0] in LOCAL_ROOTS:
                    modules.append(module)
    return modules


def validate(root):
    root = Path(root)
    entries = load_manifest(root)
    present = set(entries)
    errors = []
    for path in entries:
        if not path.endswith(".py"):
            continue
        try:
            modules = imports_in(root, path)
        except ManifestError as exc:
            errors.append(str(exc))
            continue
        for module in sorted(set(modules)):
            found = module_file(root, module)
            if found is None:
                continue
            if found == "missing":
                errors.append(f"{path}: local import {module} does not resolve to a repository module")
            elif found not in present:
                errors.append(f"{path}: local import {module} requires unstaged {found}")
    if errors:
        raise ManifestError("; ".join(errors))
    return entries


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    try:
        entries = validate(args.root)
    except ManifestError as exc:
        print("stage manifest incomplete: " + str(exc), file=sys.stderr)
        return 1
    print(f"stage manifest complete: {len(entries)} files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
