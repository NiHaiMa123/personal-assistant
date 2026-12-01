"""Update only the existing owner-memory hook in a private copy of the live entry."""
import ast
import sys
from pathlib import Path


def _attachments_guard(node):
    if not isinstance(node, ast.If) or node.orelse or len(node.body) != 1:
        return False
    expected = ast.parse('getattr(event, "attachments", None)', mode="eval").body
    return (ast.dump(node.test) == ast.dump(expected) and isinstance(node.body[0], ast.Return)
            and isinstance(node.body[0].value, ast.Constant) and node.body[0].value.value is None)


def _report_guard(node):
    if not isinstance(node, ast.If) or not isinstance(node.test, ast.Name) or node.test.id != "current":
        return False
    return any(isinstance(child, ast.Return) and child.value is not None and "'report'" in ast.unparse(child.value)
               for child in node.body)


def _open_owner_entry(action):
    """Attachments and ordinary owner text must reach memory_reply; pairing may stay in action."""
    kept = []
    removed_attachments = removed_report = False
    for node in action.body:
        if _attachments_guard(node):
            removed_attachments = True
            continue
        if _report_guard(node):
            removed_report = True
            # A paired gateway must never fall through to the pairing branch.
            node.body = [ast.Return(value=ast.Constant(None))]
            kept.append(node)
            continue
        kept.append(node)
    action.body = kept
    for node in ast.walk(action):
        if isinstance(node, ast.Return) and node.value is not None and ast.unparse(node.value).strip() == "'report'":
            raise ValueError("private QQ action still returns the legacy report early")
    return removed_attachments or removed_report


def prepare(entry, release, destination, *, chat=False, dev=False, profile=False, tasks=False, images=False):
    source = entry.read_text(encoding="utf-8")
    tree = ast.parse(source)
    hook, = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "memory_reply"]
    if isinstance(hook.body[0], ast.If):
        guard = hook.body[0]
        expected = ast.parse("not event.content.strip().startswith(('查记忆 ', '查旧记忆 '))", mode="eval").body
        if ast.dump(guard.test) != ast.dump(expected) or ast.unparse(guard.body[0]) != "return None" or guard.orelse or len(guard.body) != 1:
            raise ValueError("unexpected QQ memory guard")
        hook.body.pop(0)
    root, = [n for n in ast.walk(hook) if isinstance(n, ast.Assign) and
             any(isinstance(t, ast.Name) and t.id == "package_root" for t in n.targets)]
    constructor, = [n for n in ast.walk(hook) if isinstance(n, ast.Call) and ast.unparse(n.func) == "MemoryReplies"]
    if not isinstance(root.value, ast.Constant) or len(constructor.args) != 2:
        raise ValueError("unexpected QQ hook layout")
    root.value = ast.Constant(str(release))
    if not any(arg.arg == "dialogue_session" for arg in constructor.keywords):
        constructor.keywords.append(ast.keyword(arg="dialogue_session", value=ast.Constant("owner-c2c")))
    if chat and not any(arg.arg == "chat_socket" for arg in constructor.keywords):
        constructor.keywords.append(ast.keyword(arg="chat_socket", value=ast.Constant("/run/pa-qq-chat/chat.sock")))
    if dev and not any(arg.arg == "dev_socket" for arg in constructor.keywords):
        constructor.keywords.append(ast.keyword(arg="dev_socket", value=ast.Constant("/run/pa-qq-devin/dev.sock")))
    if profile and not any(arg.arg == "profile_path" for arg in constructor.keywords):
        constructor.keywords.append(ast.keyword(arg="profile_path", value=ast.Constant("/var/lib/pa-qq-memory/profile.sqlite3")))
    if tasks and not any(arg.arg == "task_path" for arg in constructor.keywords):
        constructor.keywords.append(ast.keyword(arg="task_path", value=ast.Constant("/var/lib/pa-tasks/tasks.sqlite")))
    lines = source.splitlines(keepends=True)
    changes = [hook]
    if images:
        action, = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "action"]
        _open_owner_entry(action)
        changes.append(action)
    for node in sorted(changes, key=lambda n: n.lineno, reverse=True):
        lines[node.lineno-1:node.end_lineno] = [ast.unparse(node) + "\n"]
    updated = "".join(lines)
    compile(updated, str(entry), "exec")
    destination.write_text(updated, encoding="utf-8")


if __name__ == "__main__":
    flags = sys.argv[4:]
    if any(flag not in ("--chat", "--dev", "--profile", "--tasks", "--images") for flag in flags) or len(flags) != len(set(flags)):
        raise SystemExit("usage: prepare_qq_entry.py ENTRY RELEASE DESTINATION [--chat] [--dev] [--profile] [--tasks] [--images]")
    prepare(*(Path(arg) for arg in sys.argv[1:4]), chat="--chat" in flags, dev="--dev" in flags, profile="--profile" in flags, tasks="--tasks" in flags, images="--images" in flags)
