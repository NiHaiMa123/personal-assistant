"""Route paired private messages to local memory, profile decisions or an optional chat socket."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from pathlib import Path
import re
import sqlite3
import sys
import time
from types import SimpleNamespace

from .context import build_context
from . import qq_images
from .backup import on_recovery_hold
from .dialogue_policy import read_question
from . import dev_session, knowledge_answer, knowledge_terms, profile_dialogue, reminder_echo
from .turn_preview import answer_text, prepare, previous_release_answer

_UNAVAILABLE = "记忆暂时不可用，请稍后再试。"
_COMMAND = re.compile(r"(查记忆|查旧记忆) ([^\s\x00-\x1f]{1,48})")
_FOLLOW = re.compile(r"(?:那|那它|它)?(?:跟(?:以前|之前|上次)(?:相比)?有变化吗|有变化吗|改过吗|之前是几点|原来是几点|上一版呢)[？?。]?")
_RECALL = {"recall", "recall_change", "recall_previous", "dated_recall"}
FOCUS_SECONDS = 600


def _digest(fields):
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def dialogue_session_key(owner, memory_path, scope, dialogue_session):
    """Stable owner conversation key shared by ingress and proactive write-backs."""
    return _digest([owner, scope, dialogue_session, str(Path(memory_path).resolve())])


def _reference(db, scope, record_id):
    # Superseding a record keeps its identity. Deletion and rowid reuse do not.
    return db.execute("""SELECT key,id,scope,kind,value,source,since,expires FROM memory
        WHERE id=? AND scope=?""", (record_id, scope)).fetchone()


class MemoryReplies:
    """Claim each inbound request once, even if a send has an ambiguous result."""

    def __init__(self, memory_path, receipt_path, *, scope, dialogue_session=None, knowledge_path=None, profile_path=None,
                 chat_socket=None, dev_socket=None, task_path=None, defer_pending=False):
        memory_path, receipt_path = Path(memory_path), Path(receipt_path)
        knowledge_path = Path(knowledge_path) if knowledge_path is not None else None
        profile_path = Path(profile_path) if profile_path is not None else None
        self.path, self.receipts, self.scope = memory_path, receipt_path, scope
        self.session = dialogue_session
        self.knowledge_path = knowledge_path
        self.profile_path = profile_path
        self.chat_socket = chat_socket
        self.dev_socket = dev_socket
        self.task_path = Path(task_path) if task_path is not None else None
        self.defer_pending = bool(defer_pending)
        if profile_path is not None:
            if not self.session:
                raise ValueError("profile commands require a dialogue session")
            for other in (memory_path, receipt_path, knowledge_path):
                if other and (profile_path.resolve() == other.resolve()
                              or (profile_path.exists() and other.exists() and profile_path.samefile(other))):
                    raise ValueError("use a separate profile store")

    @staticmethod
    def _attachment_refs(event, images):
        refs = []
        for position, item in enumerate(images):
            refs.append({"position": position,
                         "filename": (getattr(item, "filename", None) or "")[:120],
                         "content_type": (getattr(item, "content_type", None) or "")[:80]})
        return refs

    def _inbound_tables(self, receipt):
        receipt.execute("""CREATE TABLE IF NOT EXISTS qq_memory_claim(
            message_id TEXT PRIMARY KEY, claimed INTEGER NOT NULL)""")
        receipt.execute("""CREATE TABLE IF NOT EXISTS qq_inbound_event(
            message_id TEXT PRIMARY KEY, session_key TEXT NOT NULL, content TEXT NOT NULL,
            attachments TEXT NOT NULL, state TEXT NOT NULL, updated INTEGER NOT NULL)""")

    def _mark_inbound(self, message_id, state, now):
        try:
            with closing(sqlite3.connect(self.receipts, timeout=1)) as receipt, receipt:
                receipt.execute("UPDATE qq_inbound_event SET state=?,updated=? WHERE message_id=?",
                                (state, now, message_id))
        except sqlite3.Error:
            pass

    def _unified_chat(self, receipt, owner, mid, text, images, now):
        """Recover or submit one already persisted owner event exactly once."""
        from .qq_chat import OFFLINE, request
        import http.client
        receipt.commit()
        try:
            payload = qq_images.receive(images) if images else None
        except ValueError as exc:
            self._mark_inbound(mid, "failed", now)
            return str(exc) if str(exc).startswith(("一条消息", "图片链接", "暂时不能", "这张 QQ")) else "图片未能读取，请重新发送。"
        except (OSError, http.client.HTTPException):
            self._mark_inbound(mid, "failed", now)
            return "这张图片暂时没能送到主脑，请重新发送。"
        try:
            options = {"defer_pending": True} if self.defer_pending else {}
            answer = request(self._session_key(owner), text, self.chat_socket, images=payload, message_id=mid, **options)
        except (ValueError, OSError):
            # The submission result is unknown.  The durable message ID lets a
            # replayed gateway event attach to the same runtime turn instead of
            # starting a second one.
            self._mark_inbound(mid, "failed", now)
            return OFFLINE
        # The runtime turn is durable once accepted.  In two-stage mode the QQ
        # entry owns the asynchronous final delivery; a replay must not create
        # a second acknowledgement or a second waiter for the same inbound ID.
        self._mark_inbound(mid, "answered", now)
        return answer

    def reply(self, event, owner, now):
        if (not isinstance(owner, str) or not owner or event.chat_scope != "c2c" or event.chat_id != owner
                or not isinstance(event.user_id, str) or not hmac.compare_digest(event.user_id.encode(), owner.encode())
                or not isinstance(event.content, str)):
            return None
        text = event.content.strip()
        mid = event.message_id
        if not isinstance(mid, str) or not 1 <= len(mid) <= 256 or any(ord(ch) < 32 for ch in mid):
            return None
        unified = bool(self.chat_socket and self.session)
        images = qq_images.candidates(event) if unified else []
        if len(text.encode()) > 6000 or (not text and not images and unified):
            return None

        match = _COMMAND.fullmatch(text)
        intent = product = follow = selection = dev_candidate = profile_command = reminder_command = None
        if not unified:
            intent = None
            product = None
            follow = False
            selection = None
            dev_candidate = False
            if self.dev_socket and text:
                dev_candidate = text in dev_session.ENTER_COMMANDS or dev_session.dev_mode(self.dev_socket)
            profile_command = profile_dialogue.parse(text) if self.profile_path is not None else None
            reminder_command = reminder_echo.parse(text) if self.task_path is not None else None
            if not images and not match and not profile_command:
                if not self.session and not dev_candidate:
                    return None
                if 0 < len(text) <= 1000:
                    intent, product, _ = read_question(text)
                    if self.knowledge_path is not None:
                        selection = knowledge_answer.question(text)
                    if self.knowledge_path is None:
                        product = None
                    follow = bool(_FOLLOW.fullmatch(text))
                if follow:
                    intent = "recall_previous" if re.search("原来|之前是|上一版", text) else "recall_change"
                if dev_candidate:
                    intent = "dev"
                if not selection and intent != "dev" and not reminder_command and ((not product and intent not in _RECALL and intent != "greeting") or
                        (intent == "dated_recall" and not re.search("记|几点|时间|地点|日期", text))):
                    if self.chat_socket and text:
                        intent = "chat"
                    else:
                        self._leave_topic(owner, mid, now)
                        return None
        try:
            with closing(sqlite3.connect(self.receipts, timeout=1)) as receipt, receipt:
                receipt.execute("BEGIN IMMEDIATE")
                if on_recovery_hold(receipt):
                    return None
                self._inbound_tables(receipt)
                receipt.execute("DELETE FROM qq_memory_claim WHERE claimed<?", (now - 7 * 86400,))
                receipt.execute("DELETE FROM qq_inbound_event WHERE updated<?", (now - 7 * 86400,))
                first = receipt.execute("INSERT OR IGNORE INTO qq_memory_claim VALUES (?,?)", (mid, now)).rowcount == 1
                session_key = self._session_key(owner)
                if first:
                    if unified:
                        receipt.execute("""INSERT INTO qq_inbound_event VALUES(?,?,?,?,?,?)""",
                                        (mid, session_key, text, json.dumps(self._attachment_refs(event, images), ensure_ascii=False),
                                         "processing", now))
                else:
                    if not unified:
                        return None
                    prior = receipt.execute("SELECT state,updated,session_key,content FROM qq_inbound_event WHERE message_id=?",
                                            (mid,)).fetchone()
                    if prior is None or prior[0] == "answered" or prior[1] >= now - 30:
                        return None
                    if prior[2] != session_key or prior[3] != text:
                        return None
                    receipt.execute("UPDATE qq_inbound_event SET state='processing',updated=? WHERE message_id=?",
                                    (now, mid))
                if unified:
                    return self._unified_chat(receipt, owner, mid, text, images, now)
                return self._answer(receipt, owner, mid, text, match, intent, follow, product, now,
                                    profile_command, selection, dev_candidate, reminder_command)
        except sqlite3.Error:
            return None

    def _session_key(self, owner):
        return dialogue_session_key(owner, self.path, self.scope, self.session)

    def _chat(self, receipt, session_key, text, mid=None):
        from .qq_chat import OFFLINE, request
        receipt.commit()
        try:
            return request(session_key, text, self.chat_socket, message_id=mid)
        except (ValueError, OSError):
            return OFFLINE

    def _dev(self, receipt, mid, text):
        receipt.commit()
        try:
            result = dev_session.route_text(self.dev_socket, mid, text)
        except (ValueError, OSError):
            return True, "开发会话暂时不可用，请稍后再发。"
        if not result.get("routed"):
            return False, None
        return True, result.get("reply")

    def _leave_topic(self, owner, mid, now):
        # An unrelated message belongs to another handler. Clear the pointer
        # without claiming its ID or creating a state file for ordinary chat.
        try:
            uri = self.receipts.resolve().as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as receipt, receipt:
                receipt.execute("BEGIN IMMEDIATE")
                if not on_recovery_hold(receipt) and receipt.execute(
                        "SELECT 1 FROM sqlite_schema WHERE name='qq_memory_focus' AND type='table'").fetchone():
                    receipt.execute("""DELETE FROM qq_memory_focus WHERE session_key=? AND touched<=?
                        AND NOT EXISTS (SELECT 1 FROM qq_memory_claim WHERE message_id=?)""",
                        (self._session_key(owner), now, mid))
        except (OSError, sqlite3.Error):
            return
    def _answer(self, receipt, owner, mid, text, match, intent, follow, product, now, profile_command, selection, dev_candidate, reminder_command):
        session_key = None
        if reminder_command:
            # Answer private task reads locally before either development or model chat.
            receipt.commit()
            return reminder_echo.echo(self.task_path, reminder_command, now)
        if dev_candidate:
            handled, dev_reply = self._dev(receipt, mid, text)
            if handled:
                return dev_reply
            intent = None
        previous = None
        if self.session:
            session_key = self._session_key(owner)
            receipt.execute("""CREATE TABLE IF NOT EXISTS qq_memory_focus(
                session_key TEXT PRIMARY KEY, record_id INTEGER NOT NULL,
                fingerprint TEXT NOT NULL, touched INTEGER NOT NULL)""")
            receipt.execute("DELETE FROM qq_memory_focus WHERE touched<=?", (now - FOCUS_SECONDS,))
            previous = receipt.execute("""SELECT record_id,fingerprint FROM qq_memory_focus
                WHERE session_key=? AND touched<=?""", (session_key, now)).fetchone()
            receipt.execute("DELETE FROM qq_memory_focus WHERE session_key=? AND touched<=?", (session_key, now))
        if profile_command:
            # Reserve the message durably before changing the separate profile store.
            # Profile decisions must not depend on the ordinary memory database.
            receipt.commit()
            return profile_dialogue.reply(self.profile_path, self.scope, session_key, profile_command)
        if intent == "chat":
            # The unified native-agent conversation does not depend on the memory store.
            return self._chat(receipt, session_key, text, mid)
        try:
            uri = self.path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                db.execute("BEGIN")
                if on_recovery_hold(db):
                    return None
                if intent == "greeting":
                    return "你好。可以问我“日报时间？”，也可以发“日报”看今天的内容。"
                if product or selection:
                    return self._public_record(product, now, selection)
                db.row_factory = sqlite3.Row
                if match:
                    command, key = match.groups()
                    prior = command == "查旧记忆"
                    result = build_context(db, scope=self.scope, query=key, focus=key,
                                           prior=prior, now=now, max_bytes=2400)
                    reply = self._command_text(result, prior)
                    rows = result["evidence"]
                    record_id = rows[0]["id"] if len(rows) == 1 and not result["omitted"] else None
                else:
                    focus = None
                    if follow:
                        row = _reference(db, self.scope, previous[0]) if previous else None
                        if not previous and self.chat_socket:
                            return self._chat(receipt, session_key, text, mid)
                        if (not row or _digest(tuple(row)) != previous[1]
                                or (row["expires"] is not None and row["expires"] <= now)):
                            return "你想对照哪条记录？请告诉我名称。"
                        focus = row["key"]
                    turn = prepare(db, None, scope=self.scope, topic="", query=text, now=now, focus=focus, intent=intent)
                    reply = answer_text(turn)
                    cited = turn["answer"]["citations"]
                    if (self.chat_socket and intent == "recall" and not cited and not follow
                            and not re.search("记得|记忆|记的是|约的是", text)):
                        return self._chat(receipt, session_key, text, mid)
                    record_id = cited[0]["id"] if cited else None
                if session_key and record_id is not None:
                    anchor = _reference(db, self.scope, record_id)
                    receipt.execute("""INSERT INTO qq_memory_focus VALUES(?,?,?,?)
                        ON CONFLICT(session_key) DO UPDATE SET record_id=excluded.record_id,
                        fingerprint=excluded.fingerprint,touched=excluded.touched
                        WHERE qq_memory_focus.touched<=excluded.touched""",
                        (session_key, record_id, _digest(tuple(anchor)), now))
                return reply
        except (sqlite3.Error, OSError, ValueError, OverflowError):
            return _UNAVAILABLE

    def _public_record(self, product, now, selection=None):
        uri = self.knowledge_path.resolve().as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as knowledge:
                knowledge.execute("BEGIN")
                if selection:
                    return answer_text({"answer": knowledge_answer.answer(knowledge, selection, now)})
                if product in knowledge_terms.PAIRS:
                    previous = knowledge_terms.previous_answer(knowledge, now, product)
                    return (answer_text({"previous_public_check": previous}) if previous
                            else f"本地还没有可引用的{knowledge_terms.LABELS[product]}记录。")
                previous = previous_release_answer(knowledge, product, now)
        except sqlite3.Error:
            if selection:
                return "这次未能读取本地知识核验记录。"
            if product in knowledge_terms.PAIRS:
                return "这次未能读取本地套餐核验记录。"
            return "这次未能读取本地版本核验记录。"
        return (answer_text({"previous_public_check": previous}) if previous
                else "本轮没有可引用的本地版本核验记录。")

    @staticmethod
    def _command_text(result, prior):
        if not result["evidence"]:
            if result["status"] == "budget_exceeded":
                return "这条记录太长，QQ 查询不会截断记忆原文。"
            return "没找到对应的旧记录。" if prior else "没找到对应的当前记录。"
        lines = ["旧记录" if prior else "当前记录"]
        for record in result["evidence"]:
            date = datetime.fromtimestamp(record["since"], timezone(timedelta(hours=8)))
            lines.append(f'{record["key"]}：{record["value"]}\n记录日期：{date:%Y-%m-%d}｜来源：{record["source"]}')
        if result["omitted"]:
            lines.append("部分记录过长，未显示。")
        return "\n\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Preview one local QQ-shaped event from stdin.")
    parser.add_argument("--memory", type=Path, required=True)
    parser.add_argument("--receipts", type=Path, required=True)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--dialogue-session", help="enable natural memory questions for this session")
    parser.add_argument("--knowledge-db", type=Path, help="read the last locally verified public release")
    parser.add_argument("--profile-db", type=Path, help="enable explicit owner decisions in an existing private profile store")
    parser.add_argument("--dev-socket", help="route owner development mode through the local persistent Devin controller")
    parser.add_argument("--task-db", type=Path, help="read-only local reminder echo database")
    args = parser.parse_args(argv)
    for source in (args.memory, args.knowledge_db):
        if source and (source.resolve() == args.receipts.resolve()
                       or (source.exists() and args.receipts.exists() and source.samefile(args.receipts))):
            parser.error("keep receipts separate from the read-only stores")
    try:
        raw = sys.stdin.buffer.read(16385)
        if len(raw) > 16384:
            raise ValueError("event exceeds 16 KiB")
        event = json.loads(raw)
        if (not isinstance(event, dict) or set(event) != {"chat_scope", "chat_id", "user_id", "message_id", "content"}
                or not all(isinstance(v, str) for v in event.values())):
            raise ValueError("expected one local message event")
        bridge = MemoryReplies(args.memory, args.receipts, scope=args.scope, dialogue_session=args.dialogue_session,
                               knowledge_path=args.knowledge_db, profile_path=args.profile_db, dev_socket=args.dev_socket, task_path=args.task_db)
        preview = bridge.reply(SimpleNamespace(**event), args.owner, int(time.time()))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(2, f"preview failed: {exc}\n")
    print(json.dumps({"preview": preview}, ensure_ascii=False))


if __name__ == "__main__":
    main()
