"""Plan bounded knowledge review from already-sanitized records."""
__all__ = ["plan_reviews", "review_category"]
REVIEW_CATEGORIES = {
    "confirmed": "confirmed_fact",
    "community_only": "community_clue",
    "conflict": "unverified_mechanism",
    "missing_source": "unverified_mechanism",
}
SIGNAL_PRIORITY = {
    "correction": 0,
    "source_conflict": 1,
    "official_update": 2,
    "missing_source": 3,
    "first_topic": 4,
}
_SOURCE_PLAN = ("official_first", "community_evidence_if_needed")
_THIRTY_DAYS_SECONDS = 30 * 24 * 60 * 60
_MAX_TEXT_LENGTH = 128


def review_category(status):
    return REVIEW_CATEGORIES.get(status)


def valid_label(value):
    return (isinstance(value, str) and bool(value.strip()) and value.isprintable()
            and len(value) <= _MAX_TEXT_LENGTH)

def plan_reviews(events, checked, *, now, limit=3):
    """Return a bounded, prioritized list of knowledge-review candidates.
    Invalid event records are ignored. Events must not be in the future, must
    be no more than 30 days old, and must be newer than any completed check
    for the same ``(topic, version)`` pair. At most one candidate is returned
    per pair. Candidates are ordered by signal priority, then by descending
    observation time, then lexically by topic and version.
    ``topic`` and ``version`` are considered short when they contain at most
    128 characters. The returned dictionaries contain only the approved
    metadata fields and a fresh ``source_plan`` list.
    """
    if isinstance(now, bool) or not isinstance(now, int):
        raise ValueError("now must be an integer epoch")
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= 10
    ):
        raise ValueError("limit must be an integer from 1 to 10")
    if checked is None:
        checked = {}
    elif not isinstance(checked, dict):
        raise TypeError("checked must be a dict mapping (topic, version) to epochs")
    try:
        event_iterator = iter(events)
    except TypeError as exc:
        raise TypeError("events must be an iterable") from exc
    cutoff = now - _THIRTY_DAYS_SECONDS
    selected = {}

    def rank(item):
        return (SIGNAL_PRIORITY[item['signal']], -item['observed'], item['topic'], item['version'])
    for record in event_iterator:
        if not isinstance(record, dict):
            continue
        topic = record.get("topic")
        version = record.get("version")
        signal = record.get("signal")
        observed = record.get("observed")
        if not valid_label(topic) or not valid_label(version):
            continue
        if not isinstance(signal, str) or signal not in SIGNAL_PRIORITY:
            continue
        if isinstance(observed, bool) or not isinstance(observed, int):
            continue
        if observed > now or observed < cutoff:
            continue
        check_epoch = checked.get((topic, version))
        if (
            not isinstance(check_epoch, bool)
            and isinstance(check_epoch, int)
            and observed <= check_epoch
        ):
            continue
        key = (topic, version)
        candidate = {"topic": topic, "version": version, "signal": signal,
                     "observed": observed}
        old = selected.get(key)
        if old is not None and rank(old) <= rank(candidate):
            continue
        selected[key] = candidate
        if len(selected) > limit:
            del selected[max(selected, key=lambda k: rank(selected[k]))]
    return [
        {**item, "source_plan": list(_SOURCE_PLAN)}
        for item in sorted(selected.values(), key=rank)
    ]
