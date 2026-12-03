"""Read a versioned knowledge conclusion and its evidence in a single SQLite snapshot."""
from datetime import datetime
import json
import re

from .backup import on_recovery_hold
from .knowledge_public import PUBLIC_PAIRS
from .knowledge_review import REVIEW_CATEGORIES, valid_label
from .public_brief import BEIJING


def question(text):
    text = text.strip()
    match = (re.fullmatch(r"查知识\s+([^|｜\r\n]+?)(?:\s*[|｜]\s*([^|｜\r\n]+))?", text)
             or re.fullmatch(r"上次(?:查|核对)的「([^「」]+)」(?:在「([^「」]+)」版(?:本)?)?(?:怎么说|有什么结论)[？?]?", text))
    if match:
        topic = match[1].strip()
        version = match[2].strip() if match[2] is not None else None
        if valid_label(topic) and (version is None or valid_label(version)):
            return topic, version
    return None


def answer(db, selection, now):
    topic, version = selection
    def reply(status, text, citations=()):
        result = {"status": status, "text": text, "citations": list(citations)}
        if status in REVIEW_CATEGORIES:
            result["assessment"] = REVIEW_CATEGORIES[status]
        return result

    if db is None:
        return reply("missing_store", "这次没有指定可回看的知识库。")
    db.execute("SAVEPOINT knowledge_answer")
    try:
        if on_recovery_hold(db):
            return reply("recovery_hold", "这份知识库正在恢复核对中。")
        if topic in {pair[0] for pair in PUBLIC_PAIRS.values()}:
            return reply("dedicated_lookup", "请直接问对应产品的稳定版或套餐权益。")
        no_record = reply("missing", "还没有查到这个主题和版本的核验记录。")
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='knowledge_evidence'").fetchone():
            return no_record
        if version is None:
            versions = [r[0] for r in db.execute("""SELECT DISTINCT version FROM knowledge_evidence
                WHERE topic=? AND observed<=? ORDER BY version LIMIT 5""", (topic, now))]
            if not versions:
                return no_record
            if len(versions) > 1:
                labels = "、".join(versions[:4]) + ("等" if len(versions) > 4 else "")
                return reply("version_needed", f"「{topic}」有多个版本（{labels}）。要查哪一版？")
            version = versions[0]
        row = None
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='knowledge_result'").fetchone():
            row = db.execute("""SELECT j.id,j.completed,r.status,r.finding,r.citations
                FROM knowledge_result r JOIN knowledge_job j ON j.id=r.job_id
                WHERE r.topic=? AND r.version=? AND j.completed<=? ORDER BY j.id DESC LIMIT 1""",
                (topic, version, now)).fetchone()
        # A check covers only its own frozen evidence. A late correction may
        # carry an older observation time, or be in a newer in-flight batch.
        last_job = row[0] if row else 0
        outstanding = db.execute("""SELECT 1 FROM knowledge_evidence WHERE topic=? AND version=?
            AND observed<=? AND (job_id IS NULL OR job_id>?)
            AND (?=0 OR signal IN ('correction','source_conflict','official_update')) LIMIT 1""",
            (topic, version, now, last_job, last_job)).fetchone()
        label = f"「{topic}」{version}"
        if outstanding:
            return reply("pending", f"{label}还有证据待核对。")
        if row is None:
            return no_record
        _, completed, status, finding, raw = row
        stamp = datetime.fromtimestamp(completed, BEIJING).strftime("%Y-%m-%d %H:%M")
        cited = json.loads(raw)
        if status == "conflict":
            return reply(status, f"{label}的两份来源说法有冲突，分别记为“{cited[0]['finding']}”和"
                         f"“{cited[1]['finding']}”。北京时间 {stamp} 核对时仍未确认。", cited)
        if status not in ("community_only", "confirmed") or not finding or not cited:
            return reply("missing_source", f"{label}暂时没有可引用的结论。")
        origin = "社区资料" if status == "community_only" else "官方资料"
        return reply(status, f"{label}据{origin}记载，{finding}（北京时间 {stamp} 核对）。", cited)
    finally:
        db.execute("RELEASE knowledge_answer")
