"""Verify and retain product-specific observations from fixed public plan documents."""
from datetime import datetime

from . import knowledge_replay
from .backup import on_recovery_hold
from .public_brief import (BEIJING, COPILOT_TERMS_DIGEST, GEMINI_PRICING, GOOGLE_PLAN_DOCUMENTS, checked_offer,
                           copilot_terms, markdown_digest, terms_status)

PRODUCT = "copilot-free"
PAIR = ("copilot-free-completions", "current-terms")
PAIRS = {PRODUCT: PAIR, "google-ai-pro": ("google-ai-pro-cloud-credits", "current-terms"),
         "gemini-api-free": ("gemini-developer-api-free-tier", "current-terms")}
LABELS = {PRODUCT: "GitHub 套餐的代码补全额度", "google-ai-pro": "Google AI Pro 的云额度",
          "gemini-api-free": "Gemini Developer API 的免费层权益"}


def check(product, today, fetch=None):
    if product == PRODUCT:
        return copilot_terms(today) if fetch is None else copilot_terms(today, fetch)
    offer, digest, host, path = GOOGLE_PLAN_DOCUMENTS[product]
    status = terms_status(digest, markdown_digest, host, path) if fetch is None else terms_status(digest, fetch)
    return checked_offer(offer, today, status)


def expected_digest(product):
    return COPILOT_TERMS_DIGEST if product == PRODUCT else GOOGLE_PLAN_DOCUMENTS[product][1]


def finding(offer):
    if offer.url == GEMINI_PRICING:
        return f"{offer.benefit}，适用于{offer.region}。{offer.conditions}。"
    return f"{offer.plan} {offer.benefit}，{offer.conditions}。"


def record(db, offer, checked_at, product=PRODUCT):
    """Called in the same write transaction as completion when run by a worker."""
    if offer.source_status not in ("matched", "changed") or on_recovery_hold(db):
        return
    matched = offer.source_status == "matched"
    db.execute("""INSERT INTO public_plan_check VALUES (?,?,?,?,?,?)
        ON CONFLICT(product) DO UPDATE SET checked_at=excluded.checked_at,
        status=excluded.status, finding=excluded.finding, source=excluded.source,
        terms_digest=excluded.terms_digest WHERE excluded.checked_at > checked_at
        OR (excluded.checked_at = checked_at AND excluded.status='changed')""",
        (product, checked_at, offer.source_status, finding(offer) if matched else None,
         offer.url, expected_digest(product) if matched else None))


def latest(db, product=PRODUCT):
    if on_recovery_hold(db):
        return None
    row = db.execute("""SELECT checked_at,status,finding,source,terms_digest
        FROM public_plan_check WHERE product=?""", (product,)).fetchone()
    if not row:
        return None
    checked, status, text, source, digest = row
    if status == "matched" and digest != expected_digest(product):
        status = "needs_recheck"
    return {"checked_at": checked, "status": status, "source": source,
            "finding": text if status == "matched" else None}


def previous_answer(db, now, product=PRODUCT):
    row = latest(db, product)
    if not row or row["checked_at"] > now:
        return None
    stamp = datetime.fromtimestamp(row["checked_at"], BEIJING)
    detail = row["finding"] or f"{LABELS[product]}待重新核验。"
    return {"text": f"北京时间 {stamp:%Y-%m-%d %H:%M} 核验时，{detail}", "source": row["source"]}


def review(db, *, clock, fetch=None, product=PRODUCT):
    offer = None
    checked_at = None

    def lookup(topic, version):
        nonlocal offer, checked_at
        checked_at = int(clock())
        today = datetime.fromtimestamp(checked_at, BEIJING).date()
        offer = check(product, today, fetch)
        if offer.source_status == "unavailable":
            raise OSError("public plan document unavailable")
        # The undated plan document has no release/publication timestamp.
        return []

    def resolve(db, job_id, sources, now):
        record(db, offer, checked_at, product)
        status = "confirmed" if offer.source_status == "matched" else "terms_changed"
        return status, finding(offer) if status == "confirmed" else None, [
            {"url": offer.url, "kind": "official", "checked_at": checked_at}]

    return knowledge_replay.review_once(db, lookup, clock=clock, pair=PAIRS[product], resolve_checked=resolve)
