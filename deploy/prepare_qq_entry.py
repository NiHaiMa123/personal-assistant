"""Update only the existing owner-memory hook in a private copy of the live entry."""
import ast
import sys
from pathlib import Path


FAST_ACK_HELPERS = '''
PENDING_DELIVERIES = set()


def wait_pending_reply(session, pending_turn):
    from assistant_cli.qq_chat import wait_pending
    return wait_pending(session, pending_turn, "/run/pa-qq-chat/chat.sock")

'''

FAST_ACK_ON_MSG = '''async def on_msg(event_type, raw):
    if event_type != "C2C_MESSAGE_CREATE":
        return
    try:
        event = EventParser.parse(event_type, raw)
        current = OWNER.read_text().strip() if OWNER.is_file() else ""
        what = action(event, current, config, time.time())
        if what == "pair":
            with OWNER.open("x", encoding="utf-8") as f:
                f.write(event.user_id)
            print("Owner paired", flush=True)
            body = "绑定成功。以后发「日报」就能看最新一期。"
        elif what == "report":
            body = report()
        else:
            body = await asyncio.to_thread(memory_reply, event, current)
            if isinstance(body, dict) and type(body.get("pending_turn")) is int and isinstance(body.get("session"), str):
                pending = dict(body)
                started = time.monotonic()

                async def deliver_final():
                    try:
                        final = await asyncio.to_thread(wait_pending_reply, pending["session"], pending["pending_turn"])
                        if not isinstance(final, str) or not final:
                            return
                        from assistant_cli.qq_two_stage import send_text_with_reply_fallback
                        outcome = await send_text_with_reply_fallback(
                            api, "c2c", event.chat_id, final, reply_to=event.message_id,
                            elapsed=time.monotonic() - started)
                        suffix = " without quote" if outcome == "fallback" else ""
                        print("Final reply accepted by QQ" + suffix, flush=True)
                    except Exception as exc:
                        print("QQ final reply failed: " + type(exc).__name__, flush=True)

                ack = pending.get("ack")
                if isinstance(ack, str) and ack.strip():
                    try:
                        await asyncio.wait_for(api.send_text(
                            "c2c", event.chat_id, ack, reply_to=event.message_id,
                            markdown=False, retries=1), timeout=20)
                        print("Ack accepted by QQ", flush=True)
                    except Exception as exc:
                        print("QQ ack failed: " + type(exc).__name__, flush=True)
                task = asyncio.create_task(deliver_final())
                PENDING_DELIVERIES.add(task)
                task.add_done_callback(PENDING_DELIVERIES.discard)
                return
            if body is None:
                return
        if not isinstance(body, str):
            print("QQ reply dropped: unexpected pending payload", flush=True)
            return
        await asyncio.wait_for(api.send_text("c2c", event.chat_id, body, reply_to=event.message_id, markdown=False, retries=1), timeout=20)
        print("Reply accepted by QQ", flush=True)
    except Exception as e:
        print("QQ reply failed: " + type(e).__name__, flush=True)
'''


def _enable_fast_ack(source):
    # Make the small live entry send one ack, then wait for the durable final turn.
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    if not any(isinstance(node, ast.FunctionDef) and node.name == "wait_pending_reply" for node in tree.body):
        main, = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "main"]
        lines[main.lineno - 1:main.lineno - 1] = [FAST_ACK_HELPERS]
        source = "".join(lines)
        tree = ast.parse(source)
        lines = source.splitlines(keepends=True)
    main, = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "main"]
    nested, = [node for node in main.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "on_msg"]
    replacement = ast.parse(FAST_ACK_ON_MSG).body[0]
    rendered = ast.unparse(replacement)
    rendered = "\n".join("    " + line if line else line for line in rendered.splitlines()) + "\n"
    lines[nested.lineno - 1:nested.end_lineno] = [rendered]
    return "".join(lines)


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


def prepare(entry, release, destination, *, chat=False, dev=False, profile=False, tasks=False, images=False, fast_ack=False):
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
    if fast_ack and not any(arg.arg == "defer_pending" for arg in constructor.keywords):
        constructor.keywords.append(ast.keyword(arg="defer_pending", value=ast.Constant(True)))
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
    if fast_ack:
        updated = _enable_fast_ack(updated)
    compile(updated, str(entry), "exec")
    destination.write_text(updated, encoding="utf-8")


if __name__ == "__main__":
    flags = sys.argv[4:]
    if any(flag not in ("--chat", "--dev", "--profile", "--tasks", "--images", "--fast-ack") for flag in flags) or len(flags) != len(set(flags)):
        raise SystemExit("usage: prepare_qq_entry.py ENTRY RELEASE DESTINATION [--chat] [--dev] [--profile] [--tasks] [--images] [--fast-ack]")
    prepare(*(Path(arg) for arg in sys.argv[1:4]), chat="--chat" in flags, dev="--dev" in flags, profile="--profile" in flags, tasks="--tasks" in flags, images="--images" in flags, fast_ack="--fast-ack" in flags)
