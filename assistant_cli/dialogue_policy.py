"""Dialogue turn planning policy; no network, I/O or persona."""
_NO_SEARCH_INTENTS = frozenset({"greeting", "reflect", "rewrite", "creative"})
_FACTUAL_INTENTS = frozenset({"factual", "research", "compare", "troubleshoot"})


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
