"""Mediated proactive delivery ledger for public follow-up notifications."""
import json
import os
import re
import sqlite3
import time

from . import follow_tool, knowledge_public
from .__main__ import connect, state_path
from .backup import on_recovery_hold

SCHEMA = """
CREATE TABLE IF NOT EXISTS release_follow_delivery(
 token TEXT PRIMARY KEY, scope TEXT NOT NULL, topic TEXT NOT NULL,
 product TEXT NOT NULL, check_id INTEGER NOT NULL, state TEXT NOT NULL,
 attempted INTEGER NOT NULL, receipt TEXT
);
CREATE TABLE IF NOT EXISTS release_follow_delivery_event(
 generation TEXT NOT NULL, scope TEXT NOT NULL, topic TEXT NOT NULL,
 product TEXT NOT NULL, first_check INTEGER NOT NULL,
 PRIMARY KEY(generation, scope, topic, product, first_check)
)
"""


def _init(db):
    db.executescript(SCHEMA)


def _valid_token(token):
    return isinstance(token, str) and re.fullmatch("[0-9a-f]{64}", token)


def _event_start(db, item):
    # Receipt tokens remain tied to the exact check for acknowledgement.
    # Delivery identity instead follows the start of a run of the same tag.
    topic, version = knowledge_public.RELEASE_PAIRS[item["product"]]
    tag, check_id = item["tag"], item["check_id"]
    return db.execute("""SELECT j.id,j.completed
        FROM public_release_check c JOIN knowledge_job j ON j.id=c.job_id
        WHERE j.topic=? AND j.version=? AND c.tag=? AND j.id<=?
          AND j.id>COALESCE((SELECT MAX(old.id) FROM public_release_check x
              JOIN knowledge_job old ON old.id=x.job_id
              WHERE old.topic=? AND old.version=? AND x.tag<>? AND old.id<?),0)
          AND EXISTS(SELECT 1 FROM public_release_check prior
              JOIN knowledge_job before ON before.id=prior.job_id
              WHERE before.topic=j.topic AND before.version=j.version
                AND before.id<j.id AND prior.tag<>c.tag)
        ORDER BY j.id LIMIT 1""",
        (topic,version,tag,check_id,topic,version,tag,check_id)).fetchone()


def claim(db, knowledge, scope, now, limit=3):
    if not 1 <= limit <= 5:
        raise ValueError("invalid follow delivery batch")
    cutoff = int(os.environ.get("PA_FOLLOW_DELIVERY_CUTOFF", "0"))
    _init(db)
    db.execute("BEGIN IMMEDIATE")
    claimed = []
    with db:
        if on_recovery_hold(db) or on_recovery_hold(knowledge):
            return {"status": "recovery_hold", "items": []}
        for item in follow_tool.pending_all(db, knowledge, scope, now, limit=20):
            token = item.get("token")
            check_id = item.get("check_id")
            if not _valid_token(token) or not isinstance(check_id, int):
                continue
            watch = db.execute("""SELECT generation FROM release_follow
                WHERE scope=? AND topic=? AND product=?""",
                (scope,item["topic"],item["product"])).fetchone()
            event = _event_start(knowledge, item)
            if not watch or not event or not cutoff < event[1] <= now:
                continue
            fresh = db.execute("""INSERT OR IGNORE INTO release_follow_delivery_event
                 (generation,scope,topic,product,first_check) VALUES(?,?,?,?,?)""",
                 (watch[0],scope,item["topic"],item["product"],event[0])).rowcount
            if not fresh:
                continue
            inserted = db.execute("""INSERT OR IGNORE INTO release_follow_delivery
                (token,scope,topic,product,check_id,state,attempted,receipt)
                VALUES(?,?,?,?,?,'unknown',?,NULL)""",
                (token, scope, item["topic"], item["product"], check_id, now)).rowcount
            if inserted:
                claimed.append(item)
                if len(claimed) >= limit:
                    break
    return {"status": "claimed" if claimed else "no_pending", "items": claimed}


def accept(db, token, receipt, now):
    if not _valid_token(token):
        raise ValueError("invalid delivery token")
    if (not isinstance(receipt, str) or not receipt.strip() or len(receipt) > 256
            or not receipt.isprintable()):
        raise ValueError("invalid delivery receipt")
    receipt = receipt.strip()
    _init(db)
    db.execute("BEGIN IMMEDIATE")
    with db:
        row = db.execute("SELECT state,receipt FROM release_follow_delivery WHERE token=?", (token,)).fetchone()
        if row is None:
            return {"status": "stale"}
        if row["state"] == "accepted":
            return {"status": "duplicate_accepted" if row["receipt"] == receipt else "receipt_conflict"}
        db.execute("UPDATE release_follow_delivery SET state='accepted',receipt=? WHERE token=?",
                   (receipt, token))
        return {"status": "accepted"}


def execute(db, knowledge, raw, now=None):
    now = int(time.time()) if now is None else int(now)
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        raise ValueError("follow delivery instructions must be one JSON object")
    if not isinstance(data, dict) or data.get("action") not in ("claim", "accept"):
        raise ValueError("unsupported follow delivery action")
    if data["action"] == "claim":
        if set(data) != {"action"}:
            raise ValueError("claim accepts no extra fields")
        return claim(db, knowledge, "owner-c2c", now)
    if set(data) != {"action", "token", "receipt"}:
        raise ValueError("accept requires exactly token and receipt")
    return accept(db, data["token"], data["receipt"], now)


def execute_paths(raw, state=None, knowledge=None, now=None):
    if knowledge is None:
        raise ValueError("knowledge database required")
    db = connect(state or state_path())
    kd = sqlite3.connect(knowledge, timeout=5)
    try:
        return execute(db, kd, raw, now)
    finally:
        db.close()
        kd.close()
