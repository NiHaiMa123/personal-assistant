"""Dialogue turn planning policy; no network, I/O or persona."""
import re
import unicodedata
from datetime import date, datetime, timedelta

_NO_SEARCH_INTENTS = frozenset({"greeting", "reflect", "rewrite", "creative"})
_FACTUAL_INTENTS = frozenset({"factual", "research", "compare", "troubleshoot", "plan_allowance"})

# Only complete release-version questions can select an anonymous lookup.
# Keep arbitrary text, quoted examples and questions about installed versions local.
_RELEASE = re.compile(
    r"(?:请问|请帮我查一下|帮我查一下|查一下|查查)?\s*"
    r"(codex(?:\s*cli)?|gemini[ -]*cli)\s*(?:的)?(?:目前|现在|当前)?"
    r"(?:上次(?:核验|查到)的(?:稳定)?版|最新(?:稳定)?版|(?:当前)?稳定版)(?:本)?(?:号)?"
    r"(?:是(?:什么版本|哪个版本|多少|什么|哪个)|到哪(?:一)?版了|是多少号)?")
_NO_SEARCH = re.compile(
    r"(?:(?:这次|本次|这回|先|请)\s*)?(?:(?:别|不要|不用|无需|禁止|不许|不必|不)"
    r"(?:再|去|帮我)?(?:上网|联网|搜索|搜|查网)|(?:只|仅)(?:用|看|查)(?:本地|已有|上次)(?:记录|结果|资料)?|离线)")
_COPILOT_COMPLETIONS = re.compile(
    r"(?:请问\s*)?(?:github\s*)?copilot\s*(?:free|免费版)\s*(?:的)?"
    r"(?:每月(?:最多)?(?:有|能用)?多少次代码补全|每月(?:的)?代码补全额度是多少)")


_GOOGLE_PRO_CREDITS = re.compile(
    r"(?:请问\s*)?google\s*ai\s*pro\s*(?:每月(?:有|能领)?多少(?:美元)?(?:云额度|云积分|cloud\s*credits)"
    r"|(?:的)?(?:每月)?(?:云额度|云积分|cloud\s*credits)\s*(?:是多少|有多少|怎么领取))")
_GEMINI_API_FREE = re.compile(
    r"(?:请问\s*)?gemini\s*(?:developer\s*)?api\s*(?:有免费(?:层|额度)吗|(?:的)?免费层(?:有什么限制|能免费用吗))")
_JETBRAINS_STUDENT = re.compile(
    r"(?:请问\s*)?jetbrains\s*(?:学生包|学生许可|student\s+pack)\s*"
    r"(?:谁(?:能|可以)申请|(?:的)?申请条件是什么|(?:能|可以)商用吗|(?:能|可以)续期吗|怎么续期|包含哪些工具)")


def read_question(query):
    """Recognize the supported Chinese questions locally; return no query text."""
    text = unicodedata.normalize("NFKC", query).strip().casefold().strip("。.!！?？ ")
    offline = bool(_NO_SEARCH.search(text))
    # Accept a separate opt-out clause before or after the question. Retain
    # mixed clauses so extra words cannot turn a broader question into a lookup.
    parts = [part.strip() for part in re.split(r"[,;。?!]", text)]
    question = "，".join(part for part in parts if part and not _NO_SEARCH.fullmatch(part))
    if _NO_SEARCH.match(question):
        question = _NO_SEARCH.sub("", question, count=1).lstrip()
    match = _RELEASE.fullmatch(question.strip("。.!！?？ "))
    product = None
    if match:
        product = "codex" if match[1].startswith("codex") else "gemini-cli"
        intent = "factual"
        offline |= "上次" in question
    elif _COPILOT_COMPLETIONS.fullmatch(question):
        intent, product = "plan_allowance", "copilot-free"
    elif _GOOGLE_PRO_CREDITS.fullmatch(question):
        intent, product = "plan_allowance", "google-ai-pro"
    elif _GEMINI_API_FREE.fullmatch(question):
        intent, product = "plan_allowance", "gemini-api-free"
    elif _JETBRAINS_STUDENT.fullmatch(question):
        intent, product = "plan_allowance", "jetbrains-student"
    elif re.match(r"(?:请|帮我|请帮我)?(?:改写|翻译|润色|续写)", question):
        intent = "rewrite"
    elif question in {"你好", "您好", "早上好", "晚上好", "嗨"}:
        intent = "greeting"
    elif re.search(r"昨天|前天|上周|上个月|去年|[0-9]+月[0-9]+[日号]|\d{4}-\d{1,2}-\d{1,2}", question):
        intent = "dated_recall"
    elif re.search(r"跟(?:以前|之前|上次).*(?:变|改|不同|一样)|改成(?:什么|几点)|改过吗|有变化吗", question):
        intent = "recall_change"
    elif re.search(r"(?:之前|原来|以前|上一版).*(?:是什么|是多少|几点|在哪|怎么记)|(?:查旧记忆|上次改之前)", question):
        intent = "recall_previous"
    elif (re.search(r"查记忆|记的是|记得|约的是|定的是|几点|什么时候|在哪儿|在哪里", question)
          or re.fullmatch(r"[^。!?]{1,48}(?:时间|地点|日期)", question)):
        intent = "recall"
    else:
        intent = "unknown"
    return intent, product, offline


def historical_time(query, local_now):
    """Read a single explicitly named local date and time; a bare day stays ambiguous."""
    text = unicodedata.normalize("NFKC", query)
    if re.search(r"(?:UTC|GMT|[PE][SD]T|AES[TD]|AEDT|JST|CEST|CET)\b|(?<=\d)Z\b|[+-]\d{2}:?\d{2}\b"
                 r"|(?:纽约|伦敦|美东|美西|悉尼)时间",
                 text, re.ASCII | re.IGNORECASE):
        # The supported unqualified clock is Beijing time. Do not silently
        # reinterpret a named foreign clock or offset as local time.
        return None
    day = r"昨天|前天|\d{4}-\d{1,2}-\d{1,2}|\d{4}年\d{1,2}月\d{1,2}日"
    if len(re.findall(day, text)) != 1:
        return None
    if len(re.findall(r"\d{1,2}(?::\d{2}|点)", text)) != 1:
        return None
    match = re.search(rf"({day})\s*(上午|下午|晚上|凌晨)?\s*(\d{{1,2}})"
                      r"(?::(\d{2})(?![\d:])|点(半|\d{1,2}分)?(?!\d))", text)
    if not match:
        return None
    label, period, hour, minute, chinese_minute = match.groups()
    if label in ("昨天", "前天"):
        target = local_now.date() - timedelta(days=1 if label == "昨天" else 2)
    else:
        target = date(*map(int, re.findall(r"\d+", label)))
    hour = int(hour)
    if period:
        if not 1 <= hour <= 12:
            raise ValueError("ambiguous 12-hour time")
        hour = hour % 12 + (12 if period in ("下午", "晚上") else 0)
    if chinese_minute:
        minute = "30" if chinese_minute == "半" else chinese_minute[:-1]
    return datetime(target.year, target.month, target.day, hour, int(minute or 0), tzinfo=local_now.tzinfo)


def _decision(search: bool, reason: str) -> dict:
    return {
        "search": search,
        "reason": reason,
        "query_mode": "public_keywords_only" if search else "none",
        "memory_budget_bytes": 1200,
        "style": "plain",
    }


def plan_turn(
    *,
    intent: str,
    explicit_search: bool,
    asks_no_search: bool,
    needs_current: bool,
    uncertain_fact: bool,
    sensitive: bool,
) -> dict:
    """Classify whether to search. Caller supplies coarse, non-text signals.

    All searches use public keywords, irrespective of the sensitivity flag.
    This decision does not itself authorize, construct or submit a query.
    """
    if explicit_search and asks_no_search:
        return _decision(False, "conflicting_request")
    if asks_no_search:
        return _decision(False, "no_search_requested")
    if explicit_search:
        return _decision(True, "explicit_search")
    if needs_current:
        return _decision(True, "needs_current")
    if uncertain_fact:
        return _decision(True, "uncertain_fact")
    if intent in _FACTUAL_INTENTS:
        return _decision(True, "factual_intent")
    if intent in _NO_SEARCH_INTENTS:
        return _decision(False, "no_search_intent")
    return _decision(False, "unknown_intent")
