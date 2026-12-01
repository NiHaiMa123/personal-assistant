"""Structured public-source knowledge records for the owner agent."""
from datetime import datetime
import json
import re
import sqlite3
import time
from uuid import uuid4

from . import knowledge_answer, knowledge_queue, knowledge_replay
from .knowledge_review import valid_label
from .knowledge_public import PUBLIC_PAIRS
from .public_brief import BEIJING

SIGNALS = {"missing_source", "first_topic", "correction", "source_conflict", "official_update"}
KINDS = {"official", "community"}


def parse_published(value, now):
    if type(value) is int and 0 <= value <= now:
        return value
    if isinstance(value, str):
        try:
            point = datetime.strptime(value.strip(), "%Y-%m-%d").replace(tzinfo=BEIJING)
        except ValueError:
            pass
        else:
            stamp = int(point.timestamp())
            if stamp <= now:
                return stamp
    raise ValueError("published must be a past unix time or YYYY-MM-DD")


def validate_source(data, now):
    if not isinstance(data, dict):
        raise ValueError("source must be an object")
    allowed = {"action", "topic", "version", "kind", "url", "published", "finding", "signal", "observed"}
    if set(data) - allowed:
        raise ValueError("unexpected source fields")
    topic, version = data.get("topic"), data.get("version")
    if not all(valid_label(x) for x in (topic, version)):
        raise ValueError("short printable topic and version required")
    if data.get("kind") not in KINDS or data.get("signal", "first_topic") not in SIGNALS:
        raise ValueError("invalid source kind or signal")
    url = data.get("url")
    if not isinstance(url, str) or not re.fullmatch(r"https://[^\s\x00-\x1f]{1,500}", url):
        raise ValueError("public HTTPS url required")
    finding = " ".join(str(data.get("finding", "")).split())
    if not finding or len(finding) > 300 or not finding.isprintable():
        raise ValueError("one concise printable finding required")
    observed = data.get("observed", now)
    if type(observed) is not int or not 0 <= observed <= now:
        raise ValueError("observed must not be in the future")
    return {"topic": topic, "version": version, "kind": data["kind"], "url": url,
            "published": parse_published(data.get("published"), now), "finding": finding,
            "signal": data.get("signal", "first_topic"), "observed": observed}


def execute(db, raw, now=None):
    now = int(time.time()) if now is None else int(now)
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise ValueError("knowledge instructions must be one JSON object") from None
    if not isinstance(data, dict) or data.get("action") not in ("query", "record"):
        raise ValueError("unsupported knowledge action")
    knowledge_replay.init(db)
    if data["action"] == "query":
        if set(data) - {"action", "topic", "version"}:
            raise ValueError("query accepts only topic and optional version")
        topic, version = data.get("topic"), data.get("version")
        if not valid_label(topic) or (version is not None and not valid_label(version)):
            raise ValueError("invalid query labels")
        if version is not None:
            ticket = knowledge_queue.claim(db, pair=(topic, version), submitted_only=True, clock=lambda: now)
            if ticket:
                knowledge_replay.finish_review(db, ticket, [], clock=lambda: now)
        return knowledge_answer.answer(db, (topic, version), now)

    row = validate_source(data, now)
    if row["topic"] in {pair[0] for pair in PUBLIC_PAIRS.values()}:
        raise ValueError("use the dedicated product lookup")
    source = {key: row[key] for key in ("topic", "version", "kind", "url", "published", "finding")}
    knowledge_replay._validated_rows([source])
    evidence_id = uuid4().hex
    inserted = knowledge_queue.enqueue(db, evidence_id=evidence_id, topic=row["topic"], version=row["version"],
                                       signal=row["signal"], observed=row["observed"], clock=lambda: now, source=source)
    ticket = knowledge_queue.claim(db, pair=(row["topic"], row["version"]), submitted_only=True, clock=lambda: now)
    if ticket is None:
        return {"status": "queued", "inserted": inserted, "evidence_id": evidence_id}
    result = knowledge_replay.finish_review(db, ticket, [], clock=lambda: now)
    if evidence_id not in ticket["evidence_ids"]:
        return {"status": "queued", "inserted": inserted, "evidence_id": evidence_id}
    result["evidence_id"] = evidence_id
    result["inserted"] = inserted
    return result


def execute_path(path, raw, now=None):
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        return execute(db, raw, now)
    finally:
        db.close()
