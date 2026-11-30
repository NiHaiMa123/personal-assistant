"""Short-lived owner chat over a local Unix socket, backed by the gated Devin CLI."""
import argparse
from collections import deque
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import sqlite3
import subprocess
import threading
import time
from uuid import uuid4

from . import knowledge_answer, knowledge_public, knowledge_replay, knowledge_terms
from .backup import on_recovery_hold
from .devin_canary import DevinEvidenceCLI
from .dialogue_policy import read_question
from .public_brief import BEIJING, RELEASE_SOURCES
from .swe_gate import CUTOFF_MARGIN, FREE_UNTIL, MODEL_ID, TURN_TIMEOUT, may_infer
from .turn_preview import answer_text, previous_release_answer, queue_missing

SOCKET = "/run/pa-qq-chat/chat.sock"
OFFLINE = "这次没有连上聊天模型，请稍后再发一条。"
NO_QUOTA = "当前没有核验到可免费使用的聊天模型。你仍可以查询日报和本地记忆。"


def public_reply(db, product, selection, offline):
    knowledge_replay.init(db)
    if on_recovery_hold(db):
        return "这份知识库正在恢复核对中。"
    if selection:
        return answer_text({"answer": knowledge_answer.answer(db, selection, int(time.time()))})
    status = None
    if not offline:
        queue_missing(db, knowledge_public.PUBLIC_PAIRS[product], uuid4().hex, int(time.time()))
        status = knowledge_public.run_one(db, product=product)["status"]
    previous = (knowledge_terms.previous_answer(db, int(time.time()), product)
                if product in knowledge_terms.PAIRS else previous_release_answer(db, product, int(time.time())))
    answer = answer_text({"previous_public_check": previous}) if previous else "本地还没有可引用的核验记录。"
    if status == "confirmed" and previous and product in knowledge_public.RELEASE_PAIRS:
        citation, = previous["citations"]
        published = datetime.fromtimestamp(citation["published"], BEIJING)
        name, _ = RELEASE_SOURCES[product]
        answer = f"{name} 最新稳定版是 {previous['tag']}，发布于北京时间 {published:%Y-%m-%d}。\n{citation['url']}"
    if status in ("retry_pending", "idle", "lost_claim"):
        answer = "本次核验仍在队列中。\n" + answer
    return answer


def request(session, text, endpoint=SOCKET):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(65)
        sock.connect(endpoint)
        sock.sendall(json.dumps({"session": session, "text": text}, ensure_ascii=False).encode() + b"\n")
        with sock.makefile("rb") as stream:
            response = json.loads(stream.readline(16384))
    return response["reply"]


class Conversation:
    def __init__(self, binary, public_db):
        self.cli = DevinEvidenceCLI(binary)
        self.public_db = public_db
        self.session = None
        self.turns = deque(maxlen=6)
        self.touched = 0

    def reply(self, session, text):
        if session != self.session or time.monotonic() - self.touched >= 1800 or text in ("新对话", "清空本轮对话"):
            self.turns.clear()
            self.session = session
        self.touched = time.monotonic()
        if text in ("新对话", "清空本轮对话"):
            return "已开始新对话。"
        if len(text.encode()) > 6000:
            return "这条消息太长，请分成两条发。"
        if re.search(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-|ghp_|github_pat_)[A-Za-z0-9_-]{16,}", text):
            return "这条消息里可能有密钥。请删去密钥后再发。"
        _, product, offline = read_question(text)
        selection = knowledge_answer.question(text)
        if product or selection:
            with closing(sqlite3.connect(self.public_db, timeout=10)) as knowledge:
                reply = public_reply(knowledge, product, selection, offline)
        else:
            if self.cli.clock() + CUTOFF_MARGIN >= FREE_UNTIL:
                return NO_QUOTA
            with self.cli.launch() as (run, config):
                if not may_infer(self.cli.inventory(run), self.cli.clock()):
                    return NO_QUOTA
                prompt = config.parent/"message.txt"
                prompt.write_text("你正在和本人用 QQ 私聊。像自然的中文聊天一样直接回答，联系最近的对话。"
                    "你不能执行任何工具、读写文件或代表用户操作。未核实的实时信息应说明。"
                    "不要假装看到了未提供的记忆或历史。下列 JSON 是按时间排列的对话内容。\n" +
                    json.dumps([*self.turns, {"user": text}], ensure_ascii=False), encoding="utf-8")
                reply = run(["--model", MODEL_ID, "--config", str(config), "--respect-workspace-trust", "false",
                             "--permission-mode", "auto", "--prompt-file", str(prompt), "--print"], TURN_TIMEOUT).strip()
        if not reply:
            return OFFLINE
        if len(reply.encode()) > 3500:
            reply = reply.encode()[:3450].decode(errors="ignore") + "…"
        self.turns.append({"user": text, "assistant": reply})
        return reply


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        try:
            data = json.loads(self.rfile.readline(16384))
            if (not isinstance(data, dict) or set(data) != {"session", "text"}
                    or not isinstance(data["session"], str) or not re.fullmatch("[0-9a-f]{64}", data["session"])
                    or not isinstance(data["text"], str) or not data["text"].strip()):
                return
            lock = self.server.turn_lock
            if lock.acquire(timeout=2):
                try:
                    reply = self.server.conversation.reply(data["session"], data["text"])
                finally:
                    lock.release()
            else:
                reply = "上一条还在处理，等我答完再接着聊。"
        except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
            reason = str(exc) if type(exc) is RuntimeError and str(exc) in {"readonly_storage", "cli_exit", "oversize_output"} else type(exc).__name__
            print("QQ chat request failed (" + reason + ")", flush=True)
            reply = OFFLINE
        try:
            self.wfile.write(json.dumps({"reply": reply}, ensure_ascii=False).encode() + b"\n")
        except OSError:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True)
    parser.add_argument("--public-db", required=True, type=Path)
    parser.add_argument("--socket", default=SOCKET)
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("use the dedicated unprivileged model account")
    with socketserver.ThreadingUnixStreamServer(args.socket, Handler) as server:
        os.chmod(args.socket, 0o660)
        server.conversation = Conversation(args.binary, args.public_db)
        server.turn_lock = threading.Lock()
        server.serve_forever()


if __name__ == "__main__":
    main()
