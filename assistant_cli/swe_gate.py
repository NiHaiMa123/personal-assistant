"""Fail-closed SWE-2 eligibility policy; no vendor calls in this module."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import time

MODEL_ID = "swe-2-high"
# Published cutoff for ordinary SWE-2 in the self-serve CLI (Pacific midnight).
# Expiry is intentionally not overridable by the model list or an env variable.
FREE_UNTIL = int(datetime(2026, 12, 1, 8, tzinfo=timezone.utc).timestamp())
CATALOG_MAX_AGE = 30
TURN_TIMEOUT = 40
CUTOFF_MARGIN = 60


@dataclass(frozen=True)
class ModelEntry:
    model_id: str
    family: str
    tier: str
    fast: bool
    cost_text: str | None


@dataclass(frozen=True)
class Catalog:
    # An adapter sets this when it actually acquires a fresh authenticated list.
    observed_at: float
    entries: tuple[ModelEntry, ...]


def may_infer(catalog, now):
    if not isinstance(catalog, Catalog):
        return False
    if type(catalog.observed_at) not in {int, float} or type(now) not in {int, float}:
        return False
    if not math.isfinite(catalog.observed_at) or not math.isfinite(now):
        return False
    if (not 0 <= now - catalog.observed_at <= CATALOG_MAX_AGE
            or now + CUTOFF_MARGIN >= FREE_UNTIL):
        return False
    if not isinstance(catalog.entries, tuple) or not all(
        isinstance(entry, ModelEntry) for entry in catalog.entries
    ):
        return False
    target = [entry for entry in catalog.entries if entry.model_id == MODEL_ID]
    if len(target) != 1:
        return False
    row = target[0]
    return (row.family == "swe-2" and row.tier == "Free" and row.fast is False
            and (row.cost_text is None or row.cost_text == ""))


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate response field")
        result[key] = value
    return result


def _selection(raw, ids):
    if not isinstance(raw, str) or len(raw) > 512:
        raise ValueError("invalid model reply")
    result = json.loads(raw, object_pairs_hook=_unique_fields)
    if not isinstance(result, dict) or set(result) != {"evidence_id"}:
        raise ValueError("invalid model reply fields")
    pick = result["evidence_id"]
    if type(pick) is not int or pick not in ids:
        raise ValueError("model cited unknown evidence")
    return pick


def choose(records, *, get_catalog, infer, now=time.time, diagnostics=False):
    """Choose only an already-vetted evidence ID. The newest-first local order
    is the fallback. The caller must send only evidence authorized for the
    transport; keep this feature out of the production path until validated.

    get_catalog() is an authenticated, read-only catalog refresh. infer is a
    trusted adapter which must hold model and speed fixed, apply its own
    deadline, have no enabled tools, and never try another model or a retry.
    """
    rows = tuple(records)
    if not rows:
        return {"evidence_id": None, "route": "no_evidence"}
    ids = tuple(row["id"] for row in rows)
    fallback = {"evidence_id": ids[0], "route": "local_rules"}
    def local(reason):
        return fallback | {"reason": reason} if diagnostics else fallback
    if len(rows) > 8 or any(type(i) is not int for i in ids) or len(set(ids)) != len(ids):
        return local("candidate_set")
    phase = "catalog"
    try:
        if now() + CUTOFF_MARGIN >= FREE_UNTIL:
            return local("price_window_ended")
        catalog = get_catalog()
        if not may_infer(catalog, now()):
            return local("catalog_ineligible")
        # No free-form model answer is ever used as a user-facing claim.
        phase = "inference"
        raw = infer(model_id=MODEL_ID, fast=False, timeout=TURN_TIMEOUT, records=rows)
        phase = "response"
        picked = _selection(raw, ids)
        return {"evidence_id": picked, "route": MODEL_ID}
    except (OSError, TimeoutError, ValueError, TypeError, RuntimeError) as exc:
        reason = str(exc) if type(exc) is RuntimeError and str(exc) in {
            "readonly_storage", "cli_exit", "oversize_output"} else "unavailable"
        return local(phase + "_" + reason)
