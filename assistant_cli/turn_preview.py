"""Assemble a dialogue turn with optional fixed, anonymous public release lookup."""

import argparse
from contextlib import closing, ExitStack
from datetime import datetime
from functools import partial
from http.client import HTTPException
from pathlib import Path
import re
import sqlite3
import time

from .__main__ import connect, state_path
from .context import build_context, encode, norm
from .backup import on_recovery_hold
from .dialogue_policy import historical_time, plan_turn, read_question
from .profile import packet
from .public_brief import BEIJING, RELEASE_SOURCES, fetch_release, release_evidence
from . import knowledge_answer, knowledge_queue, knowledge_replay, knowledge_terms
from .knowledge_public import RELEASE_PAIRS, latest
from .release_followup import pending, supersede


def _time_note(record):
    if not record["key"].endswith("时间"):
        return None
    # Only move a qualifier when it applies to the whole, unambiguous clock
    # value. Keep conditional, quoted and free-form records verbatim.
    return re.fullmatch(r"((?:[01]?\d|2[0-3]):[0-5]\d)[，,]\s*(暂定|已确认)", record["value"])


def memory_reply(db, scope, query, context, now, *, compare=False, previous_only=False):
    rows = context["evidence"]
    if not rows:
        text = ("这条记录超出了本轮读取长度。" if context["status"] == "budget_exceeded"
                else "这个项目里还没有查到对应的记录。")
        return {"text": text, "citations": []}
    if len(rows) != 1 or context["omitted"]:
        keys = list(dict.fromkeys(r["key"] for r in rows))
        text = "你想查哪一条：" + "、".join(keys) + "？" if len(keys) > 1 else "这个名称对应多条记录，暂时无法确定是哪一条。"
        return {"text": text, "keys": keys, "citations": []}
    current = rows[0]
    cited = [current]
    text = current["value"]
    current_time = _time_note(current)
    if current_time and not (compare or previous_only):
        clock, status = current_time.groups()
        event = current["key"].removesuffix("时间")
        action = f" {event}" if event else ""
        text = f"暂定 {clock}{action}。" if status == "暂定" else f"{clock}{action}，已确认。"
    if compare or previous_only:
        prior = build_context(db, scope=scope, query=query, now=now, focus=current["key"],
                              prior=True, prior_kind=current["kind"])
        if prior["evidence"]:
            previous = prior["evidence"][0]
            if previous_only:
                cited = [previous]
                text = f"上一版记的是“{previous['value']}”。"
            else:
                cited.append(previous)
                previous_time = _time_note(previous)
                if current_time and previous_time:
                    before, status = previous_time.groups()
                    old = f"原先暂定 {before}" if status == "暂定" else f"原先是 {before}，已确认"
                    text = f"现在是 {current_time[1]}，{current_time[2]}。{old}。"
                else:
                    text = f"现在记的是“{current['value']}”。之前记的是“{previous['value']}”。"
        else:
            if previous_only:
                return {"text": "没有查到上一版记录。", "citations": []}
            text = f"当前记录是“{current['value']}”。我没有查到可对照的上一版。"
    return {"text": text, "citations": [{k: r[k] for k in ("id", "since", "source")} for r in cited]}


def previous_release_answer(db, product, now):
    previous = latest(db, product)
    if not previous or previous["checked_at"] > now:
        return None
    name, _ = RELEASE_SOURCES[product]
    checked = datetime.fromtimestamp(previous["checked_at"], BEIJING)
    return {"text": f"北京时间 {checked:%Y-%m-%d %H:%M} 核验时，{name} 的稳定版是 {previous['tag']}。",
            **previous}


def queue_missing(db, pair, evidence_id, observed):
    if on_recovery_hold(db):
        return "recovery_hold"
    inserted = knowledge_queue.enqueue(db, evidence_id=evidence_id, topic=pair[0], version=pair[1],
                                       signal="missing_source", observed=observed)
    return "queued" if inserted else "already_recorded"


def prepare(db, profile_db, *, scope, topic, query, now, release_lookup=None,
            review_db=None, review_id=None, observed=None, release_product=None, focus=None, allow_public=False, **signals):
    if on_recovery_hold(db):
        return {"status": "recovery_hold"}
    selection = knowledge_answer.question(query)
    if selection:
        return {"answer": knowledge_answer.answer(review_db, selection, now)}
    signals = {"intent": None, "explicit_search": False, "asks_no_search": False, "needs_current": False,
               "uncertain_fact": False, "sensitive": False, **signals}
    inferred, detected_product, offline = read_question(query)
    automatic = signals.get("intent") is None
    if automatic:
        signals["intent"] = inferred
    if inferred == "plan_allowance" and (release_product or release_lookup):
        return {"status": "source_mismatch", "answer": {"text": "这个问题需要核对对应的官方套餐条款。", "citations": []}}
    if automatic and detected_product and release_product and detected_product != release_product:
        return {"status": "source_mismatch", "answer": {"text": "问题中的产品与指定的查询来源不同，请确认要查哪个产品。", "citations": []}}
    signals["asks_no_search"] |= offline
    if allow_public and detected_product in RELEASE_PAIRS and release_lookup is None:
        release_product = detected_product
        release_lookup = partial(fetch_release, detected_product)
    wants_release = release_lookup is not None or (automatic and detected_product in RELEASE_PAIRS)
    release_product = release_product or detected_product or "codex"
    plan = plan_turn(**signals)
    as_of = None
    point = None
    if signals["intent"] == "dated_recall":
        try:
            point = historical_time(query, datetime.fromtimestamp(now, BEIJING))
            if point is not None:
                as_of = int(point.timestamp())
        except (ValueError, OverflowError, OSError):
            point = None
        if as_of is None or as_of > now:
            message = ("那个时间点还没到。" if as_of is not None else
                       "你要查北京时间几点的记录？可以写“昨天 14:00”或给出具体日期和时间。")
            return {"plan": plan, "answer": {"text": message, "citations": []}}
    result = {
        "plan": plan,
        "memory": build_context(db, scope=scope, query=query, now=now, focus=focus,
                                as_of=as_of,
                                compare_current=signals["intent"] in ("recall_change", "recall_previous")),
    }
    if profile_db is not None:
        result["profile"] = packet(profile_db, scope=scope, topic=topic, now=now,
                                   max_bytes=plan["memory_budget_bytes"])
    intent = signals["intent"]
    if review_db is not None:
        knowledge_replay.init(review_db)
    exact_key = automatic and intent == "unknown" and any(
        norm(r["key"]) == norm(query).strip(" ?？") for r in result["memory"]["evidence"])
    if intent in ("recall", "recall_change", "recall_previous") or exact_key:
        result["answer"] = memory_reply(db, scope, query, result["memory"], now,
                                        compare=intent == "recall_change", previous_only=intent == "recall_previous")
    elif intent == "dated_recall":
        answer = memory_reply(db, scope, query, result["memory"], now)
        if answer["citations"]:
            value = result["memory"]["evidence"][0]["value"]
            answer["text"] = f"北京时间 {point:%Y-%m-%d %H:%M}，当时记的是“{value}”。"
        result["answer"] = answer
    elif automatic and intent == "greeting":
        result["answer"] = {"text": "你好。", "citations": []}
    elif inferred == intent == "plan_allowance":
        label = knowledge_terms.LABELS[detected_product]
        if allow_public and plan["search"]:
            offer = knowledge_terms.check(detected_product, datetime.fromtimestamp(now, BEIJING).date())
            if review_db is not None and offer.source_status in ("changed", "matched"):
                review_db.execute("BEGIN IMMEDIATE")
                with review_db:
                    knowledge_terms.record(review_db, offer, now, detected_product)
            if offer.source_status == "matched":
                text = knowledge_terms.finding(offer)
            elif offer.source_status == "changed":
                text = f"官方条款有变，{label}还需核对。"
            else:
                text = f"这次没能读取官方条款，{label}待核实。"
            result["public_answer"] = {"status": "confirmed" if offer.source_status == "matched" else "unverified",
                                       "text": text, "source": offer.url}
            references = knowledge_terms.reference_urls(offer)
            if references:
                result["public_answer"]["citations"] = [{"url": url} for url in references]
            if review_db is not None and review_id is not None and offer.source_status != "matched":
                result["review"] = queue_missing(review_db, knowledge_terms.PAIRS[detected_product], review_id, observed)
        else:
            previous = knowledge_terms.previous_answer(review_db, now, detected_product) if review_db is not None else None
            if previous:
                result["previous_public_check"] = previous
            else:
                result["answer"] = {"text": f"本地还没有可引用的{label}记录。", "citations": []}
    if plan["search"] and release_lookup is not None:
        name, _ = RELEASE_SOURCES[release_product]
        preceding = latest(review_db, release_product) if review_db is not None else None
        # This callable accepts no personal query, memory, topic or profile.
        try:
            tag, url, published = release_evidence(release_lookup(), datetime.fromtimestamp(now, BEIJING), release_product)
            result["public_answer"] = {"status": "confirmed", "source": url,
                "text": f"{name} 最新稳定版是 {tag}，发布于北京时间 {published.astimezone(BEIJING):%Y-%m-%d}。"}
            if preceding and preceding["tag"] != tag:
                supersede(db, scope, topic, release_product, preceding["check_id"])
        except (OSError, ValueError, HTTPException):
            result["public_answer"] = {"status": "unverified", "text": f"这次没能核实 {name} 的最新稳定版。"}
            if review_db is not None and review_id is not None:
                result["review"] = queue_missing(review_db, RELEASE_PAIRS[release_product], review_id, observed)
    if (review_db is not None and wants_release and
            (release_lookup is None or signals["asks_no_search"] or result.get("public_answer", {}).get("status") == "unverified")):
        previous = previous_release_answer(review_db, release_product, now)
        if previous:
            result["previous_public_check"] = previous
    if review_db is not None:
        updates = pending(db, review_db, scope, topic, now)
        if wants_release and result.get("public_answer", {}).get("status") == "confirmed":
            # A direct answer takes precedence over a potentially older check.
            for item in updates:
                if item["product"] == release_product and item["citations"][0]["url"] == result["public_answer"]["source"]:
                    result["public_answer"]["followup_token"] = item["token"]
            updates = [item for item in updates if item["product"] != release_product]
        if updates:
            result["release_followups"] = updates
    if automatic and not any(k in result for k in ("answer", "public_answer", "previous_public_check")):
        if wants_release:
            text = "本轮没有可引用的本地版本核验记录。"
        else:
            text = "你想查项目里的哪条记录？"
        result["answer"] = {"text": text, "citations": []}
    return result


def answer_text(turn):
    if turn.get("status") == "recovery_hold":
        return "这份数据正在恢复核对中。"
    lines = []
    for key in ("public_answer", "previous_public_check", "answer"):
        part = turn.get(key)
        if part:
            lines.append(part["text"])
            if part.get("source"):
                lines.append(part["source"])
            for citation in part.get("citations", ()):
                lines.append(citation["url"] if "url" in citation else f"记录 {citation['id']} · {citation['source']}")
    for item in turn.get("release_followups", ()):
        lines.extend([item["text"], item["citations"][0]["url"]])
    return "\n".join(lines) or "这次没有可展示的回答。"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("scope", "topic", "query"):
        parser.add_argument(name)
    parser.add_argument("--intent", help="override local recognition of supported questions")
    parser.add_argument("--text", action="store_true", help="show the answer and its evidence")
    parser.add_argument("--focus", help="known memory key for an explicit comparison")
    lookups = parser.add_mutually_exclusive_group()
    lookups.add_argument("--public", dest="allow_public", action="store_true",
                         help="allow a supported public question to read its official source")
    lookups.add_argument("--lookup-codex-release", dest="release_product", action="store_const", const="codex",
                        help="allow the fixed public release lookup when the turn calls for research")
    lookups.add_argument("--lookup-release", dest="release_product", choices=RELEASE_SOURCES)
    parser.add_argument("--knowledge-db", type=Path, help="use this store for public checks and pending evidence")
    parser.add_argument("--review-id", help="stable sanitized ID of the originating evidence")
    parser.add_argument("--observed", type=int, help="original evidence timestamp")
    for name in ("explicit-search", "asks-no-search", "needs-current", "uncertain-fact", "sensitive"):
        parser.add_argument("--" + name, action="store_true")
    args = vars(parser.parse_args(argv))
    as_text = args.pop("text")
    product = args.pop("release_product")
    lookup = partial(fetch_release, product) if product else None
    queue_path, review_id, observed = (args.pop(k) for k in ("knowledge_db", "review_id", "observed"))
    _, detected, _ = read_question(args["query"])
    automatic_source = args["allow_public"] and detected is not None
    if (review_id is not None or observed is not None) and (
            not (lookup or automatic_source) or queue_path is None or not review_id or observed is None):
        parser.error("enqueuing needs a supported public source, --knowledge-db, --review-id and --observed")
    path = state_path()
    with ExitStack() as stack:
        db = stack.enter_context(closing(connect(path)))
        profiles = stack.enter_context(closing(connect(path.with_name("profile.sqlite3"))))
        review_db = stack.enter_context(closing(sqlite3.connect(queue_path))) if queue_path else None
        turn = prepare(db, profiles, now=int(time.time()), release_lookup=lookup, review_db=review_db,
                       review_id=review_id, observed=observed, release_product=product, **args)
        print(answer_text(turn) if as_text else encode(turn))


if __name__ == "__main__":
    main()
