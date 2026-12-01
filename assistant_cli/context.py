"""Bounded project evidence for a new model session. Does not invoke a model."""
import json
import unicodedata

MIN_BYTES, MAX_BYTES, MAX_ITEMS = 512, 8192, 8

def encode(packet):
    return json.dumps(packet, ensure_ascii=False, separators=(",", ":"))

def norm(value):
    return unicodedata.normalize("NFKC", value).strip().casefold()

def build_context(db, *, scope, query, now, focus=None, prior=False, as_of=None,
                  max_bytes=2400, compare_current=False, prior_kind=None):
    if not MIN_BYTES <= max_bytes <= MAX_BYTES:
        raise ValueError("context budget must be between 512 and 8192 UTF-8 bytes")
    if not norm(query) or len(query) > 1000 or not norm(scope):
        raise ValueError("nonempty scope and a query of at most 1000 characters required")
    if prior and (not focus or as_of is not None):
        raise ValueError("--prior requires --focus and cannot be combined with --as-of")
    if as_of is not None and as_of > now:
        raise ValueError("cannot fetch evidence from the future")
    at = now if as_of is None else as_of
    # The caller selects the project; this function never searches another scope.
    rows = db.execute("""SELECT * FROM memory
        WHERE scope=? AND since<=? AND (superseded IS NULL OR superseded>?)
        AND (expires IS NULL OR expires>?)""", (scope,at,at,at)).fetchall()
    from .memory_ops import effective_rows
    rows = effective_rows(rows, at)
    searchable = [r for r in rows if r["kind"] not in {"alias","subscription","feedback"}]
    needle = norm(query)
    keys = {r["key"] for r in searchable if norm(r["key"]) and norm(r["key"]) in needle}
    for r in rows:
        if r["kind"] != "alias":
            continue
        aliases = [norm(a) for a in r["value"].split("|")]
        if any(len(a) >= 2 and a in needle for a in aliases):
            keys.add(r["key"])
    if focus:
        keys = {focus}
    if prior:
        previous = db.execute("""SELECT id,kind,key,value,source,since,superseded,expires
            FROM memory WHERE scope=? AND key=? AND kind NOT IN ('alias','subscription','feedback')
            AND superseded<=? AND since<superseded AND (? IS NULL OR kind=?)
            ORDER BY superseded DESC,id DESC LIMIT 1""", (scope,focus,now,prior_kind,prior_kind)).fetchone()
        matches = [previous] if previous else []
    elif not focus and not compare_current and as_of is None and any(a in needle for a in ("之前","原来","以前")):
        # A historical request without an explicit date or a known fact is not
        # resolved by guessing which change the owner is referring to.
        matches = []
        keys = set()
    else:
        matches = sorted((r for r in searchable if r["key"] in keys),
                         key=lambda r: (r["since"],r["id"]), reverse=True)
    # The question is already available to the caller; don't duplicate it here.
    packet = {"version": 1, "as_of": at, "mode": "prior" if prior else "as_of",
              "status": "no_evidence", "omitted": 0, "evidence": []}
    for row in matches:
        if len(packet["evidence"]) >= MAX_ITEMS:
            packet["omitted"] += 1
            continue
        packet["evidence"].append({k: row[k] for k in ("id","kind","key","value","source","since","superseded","expires")})
        packet["status"] = "evidence_found"
        # Reserve space for omission counters and avoid partial facts.
        if len(encode(packet).encode("utf-8")) > max_bytes - 16:
            packet["evidence"].pop()
            packet["omitted"] += 1
    if not packet["evidence"]:
        packet["status"] = "budget_exceeded" if packet["omitted"] else "no_evidence"
    return packet
