"""Read-only, evidence-based retention projection for existing memory objects.

This module creates no state and never deletes or rewrites a source record. It
classifies one current object version using receipt-bound applied usage only.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

import companion_growth_store as growth
import companion_learning_usage as usage


LONG_TERM_MIN_APPLIED_RECEIPTS = 3
LONG_TERM_MIN_ACTIVE_DAYS = 2
SLEEP_AFTER_DAYS = 90
MAX_USE_VALUE_RECEIPTS = 4


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _source_policy(conn: sqlite3.Connection, scope_key: str, target_kind: str,
                   target_id: str, target_version: str) -> dict[str, Any]:
    if target_kind == "growth_revision":
        revision = int(target_version.split(":", 1)[1])
        row = conn.execute("SELECT snapshot_json,created_at FROM growth_revisions WHERE scope_key=? AND candidate_id=? AND revision=?",
                           (scope_key, target_id, revision)).fetchone()
        if row is None:
            return {"created_at": None, "protected": False, "protection_reason": None}
        snapshot = json.loads(row[0])
        protected = bool(snapshot.get("protected") or snapshot.get("commitment"))
        reasons = []
        if snapshot.get("protected"):
            reasons.append("owner_protected")
        if snapshot.get("commitment"):
            reasons.append("commitment")
        return {"created_at": row[1], "protected": protected,
                "protection_reason": ",".join(reasons) or None}
    if target_kind == "experience_candidate":
        row = conn.execute("""SELECT c.created_at,e.event_json FROM experience_candidates c
            JOIN experience_events e ON e.scope_key=c.scope_key AND e.event_id=c.event_id
            WHERE c.scope_key=? AND c.candidate_id=? AND c.source_hash=?""",
            (scope_key, target_id, target_version.split(":", 2)[2])).fetchone()
        if row is None:
            return {"created_at": None, "protected": False, "protection_reason": None}
        event = json.loads(row[1])
        retention_kind = event.get("retention_kind")
        protected = retention_kind in {"explicit_agreement", "self_identity", "commitment"}
        return {"created_at": event.get("occurred_at") or row[0], "protected": protected,
                "protection_reason": retention_kind if protected else None}
    row = conn.execute("SELECT kind,state,updated_at FROM learning_entries WHERE scope_key=? AND entry_id=?",
                       (scope_key, target_id)).fetchone()
    if row is None:
        return {"created_at": None, "protected": False, "protection_reason": None}
    # Confirmed facts and slang are retained as useful low-frequency knowledge.
    protected = row[1] == "confirmed" and row[0] in {"fact", "slang"}
    return {"created_at": row[2], "protected": protected,
            "protection_reason": "confirmed_fact_or_slang" if protected else None}


def assess_retention(conn: sqlite3.Connection, scope: dict[str, Any], *, target_kind: str,
                     target_id: str, target_version: str | None = None,
                     now: str | datetime | None = None) -> dict[str, Any]:
    """Return an explainable schedule projection for an exact object/version.

    `retrieved`, `prompt_assembled`, `no_opportunity`, and `unknown` never add
    use value. Only unique `accepted_reply/applied` receipts count. A stale
    version remains auditable but receives no current-version schedule score.
    """
    scope_key, _ = growth.normalize_scope(scope)
    if target_version is None:
        target = usage.resolve_target(conn, scope, target_kind, target_id)
        target_version = target["target_version"]
    if not isinstance(target_version, str) or not target_version:
        raise growth.GrowthStoreError("usage_target_version_invalid")
    all_usage = usage.list_typed_usage(conn, scope, target_kind=target_kind,
                                       target_id=target_id, target_version=target_version)
    try:
        current = usage.resolve_target(conn, scope, target_kind, target_id)
        is_current = current["target_version"] == target_version
    except (growth.GrowthStoreError, sqlite3.Error, ValueError, TypeError):
        current = None
        is_current = False

    applied_rows = [row for row in all_usage if row["stage"] == "accepted_reply" and row["outcome"] == "applied"]
    receipts: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in applied_rows:
        key = (row["run_id"], row["turn_id"], row["receipt_id"])
        receipts[key] = row
    applied_count = len(receipts)
    active_days = set()
    applied_times = []
    for row in receipts.values():
        instant = _parse_time(row["created_at"])
        if instant is not None:
            active_days.add(instant.date().isoformat())
            applied_times.append(instant)
    latest_applied_at = max(applied_times).isoformat() if applied_times else None

    when = now or datetime.now(timezone.utc)
    if isinstance(when, str):
        parsed_now = _parse_time(when)
        if parsed_now is None:
            raise growth.GrowthStoreError("retention_time_invalid")
        when = parsed_now
    elif isinstance(when, datetime):
        if when.tzinfo is None:
            raise growth.GrowthStoreError("retention_time_invalid")
        when = when.astimezone(timezone.utc)
    else:
        raise growth.GrowthStoreError("retention_time_invalid")

    source = _source_policy(conn, scope_key, target_kind, target_id, target_version)
    created = _parse_time(source.get("created_at"))
    age_days = max(0, (when - created).days) if created else None
    protected = bool(source.get("protected"))
    use_value = round(min(1.0, applied_count / MAX_USE_VALUE_RECEIPTS), 3) if is_current else 0.0

    if not is_current:
        schedule, reason = "historical_only", "target_version_is_not_current"
    elif protected:
        schedule, reason = "protected", source.get("protection_reason") or "source_protection_rule"
    elif applied_count >= LONG_TERM_MIN_APPLIED_RECEIPTS and len(active_days) >= LONG_TERM_MIN_ACTIVE_DAYS:
        schedule, reason = "long_term", "repeated_applied_receipts_across_multiple_days"
    elif age_days is not None and age_days >= SLEEP_AFTER_DAYS and applied_count == 0:
        schedule, reason = "sleep", "old_and_no_actual_applied_receipts"
    else:
        schedule, reason = "active", "not_yet_eligible_for_long_term_or_sleep"

    return {
        "status": "ok", "target_kind": target_kind, "target_id": target_id,
        "target_version": target_version, "is_current_version": is_current,
        "schedule": schedule, "reason": reason, "protected": protected,
        "protection_reason": source.get("protection_reason"), "age_days": age_days,
        "use_value": use_value, "use_value_basis": f"{applied_count}/{MAX_USE_VALUE_RECEIPTS} unique applied receipts, capped at 1",
        "applied_receipt_count": applied_count, "applied_active_days": len(active_days),
        "last_applied_at": latest_applied_at,
        "retrieved_count": sum(row["stage"] == "retrieved" for row in all_usage),
        "prompt_assembled_count": sum(row["stage"] == "prompt_assembled" for row in all_usage),
        "no_opportunity_count": sum(row["stage"] == "accepted_reply" and row["outcome"] == "no_opportunity" for row in all_usage),
        "unknown_count": sum(row["stage"] == "accepted_reply" and row["outcome"] == "unknown" for row in all_usage),
        "physical_delete": False,
    }
