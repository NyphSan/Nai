"""Receipt-bound usage assessment for typed memory refs and legacy growth rows."""

from __future__ import annotations

import sqlite3
from typing import Any

import companion_growth_store as growth
import companion_learning_usage as usage


MAX_LEGACY_ITEMS = 6
MAX_TYPED_ITEMS = 3
MAX_COMBINED_ITEMS = MAX_LEGACY_ITEMS + MAX_TYPED_ITEMS


def _legacy_items(rows: Any) -> list[dict[str, Any]]:
    if not isinstance(rows, list) or len(rows) > MAX_LEGACY_ITEMS:
        raise growth.GrowthStoreError("usage_assessment_input_invalid")
    result = []
    for row in rows:
        if not isinstance(row, dict):
            raise growth.GrowthStoreError("usage_assessment_input_invalid")
        candidate_id, revision, request_id, summary = (row.get("candidate_id"), row.get("revision"),
                                                         row.get("request_id"), row.get("summary"))
        if (not isinstance(candidate_id, str) or type(revision) is not int or revision < 1
                or not isinstance(request_id, str) or not isinstance(summary, str)):
            raise growth.GrowthStoreError("usage_assessment_input_invalid")
        result.append({"target_kind": "growth_revision", "target_id": candidate_id,
            "target_version": f"rev:{revision}", "request_id": request_id, "summary": summary})
    return result


def _typed_prompt_items(conn: sqlite3.Connection, scope: dict[str, Any], request_id: str,
                        accepted_replies: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    rows = usage.list_typed_usage(conn, scope, limit=500)
    prompt_rows = [row for row in rows if row["target_kind"] != "growth_revision"
                   and row["request_id"] == request_id and row["stage"] == "prompt_assembled"]
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    cached_count = 0
    reply_keys = {(row["run_id"], row["turn_id"], row["receipt_id"]) for row in accepted_replies}
    for row in prompt_rows:
        key = (row["target_kind"], row["target_id"], row["target_version"])
        if key in seen:
            continue
        seen.add(key)
        try:
            source = usage.resolve_target(conn, scope, row["target_kind"], row["target_id"])
        except growth.GrowthStoreError:
            # A corrected or otherwise stale target must never inherit the old
            # version's accepted-reply usage.
            continue
        if source["target_version"] != row["target_version"]:
            continue
        prior = usage.list_typed_usage(conn, scope, target_kind=row["target_kind"],
            target_id=row["target_id"], target_version=row["target_version"], limit=500)
        prior_receipts = {(item["run_id"], item["turn_id"], item["receipt_id"])
            for item in prior if item["stage"] == "accepted_reply"}
        available_reply_keys = reply_keys - prior_receipts
        if reply_keys and not available_reply_keys:
            cached_count += 1
            continue
        summary = source.get("summary") or source.get("meaning") or source.get("key")
        if not isinstance(summary, str) or not summary.strip():
            continue
        items.append({"target_kind": row["target_kind"], "target_id": row["target_id"],
            "target_version": row["target_version"], "request_id": request_id, "summary": summary})
        if len(items) >= MAX_TYPED_ITEMS:
            break
    return items, cached_count


def assess_observed_memories(conn: sqlite3.Connection, scope: dict[str, Any], event: dict[str, Any],
                             accepted_replies: list[dict[str, Any]], request_id: str,
                             legacy_pending: list[dict[str, Any]], *, structured_call=None) -> dict[str, Any]:
    """Assess assembled typed memories with legacy growth candidates in one call.

    The caller supplies only already-verified accepted replies and its legacy
    pending rows. Typed refs are loaded from same-scope prompt_assembled usage.
    """
    if (not isinstance(request_id, str) or not request_id or len(request_id) > 200
            or not isinstance(accepted_replies, list)):
        raise growth.GrowthStoreError("request_id_invalid")
    legacy = _legacy_items(legacy_pending)
    typed, cached_count = _typed_prompt_items(conn, scope, request_id, accepted_replies)
    if len(typed) > MAX_TYPED_ITEMS or len(legacy) + len(typed) > MAX_COMBINED_ITEMS:
        raise growth.GrowthStoreError("usage_assessment_input_invalid")

    # Preserve old callback and result contracts whenever no typed memory is
    # awaiting its first receipt-bound outcome.
    if not typed:
        assessed = usage.assess_semantic_use(legacy_pending, event, accepted_replies,
                                             structured_call=structured_call) if legacy else []
        return {"legacy_assessments": assessed, "memory_usage_count": 0,
                "cached_memory_count": cached_count}
    combined = typed + legacy
    assessed = usage.assess_memory_use(combined, event, accepted_replies, structured_call=structured_call)
    legacy_ids = {(row["target_id"], row["target_version"], row["request_id"])
                  for row in legacy}
    legacy_results = []
    typed_results = []
    for row in assessed:
        key = (row["target_id"], row["target_version"], row["request_id"])
        if row["target_kind"] == "growth_revision" and key in legacy_ids:
            legacy_results.append({"candidate_id": row["target_id"],
                "revision": int(row["target_version"].split(":", 1)[1]), "request_id": row["request_id"],
                "run_id": row["run_id"], "turn_id": row["turn_id"], "receipt_id": row["receipt_id"],
                "outcome": row["outcome"], "basis": row["basis"], "evidence_ref": row["evidence_ref"],
                "excerpt": row["excerpt"]})
            continue
        typed_results.append(row)

    memory_usage_count = 0
    for row in typed_results:
        try:
            source = usage.resolve_target(conn, scope, row["target_kind"], row["target_id"])
        except growth.GrowthStoreError:
            continue
        if source["target_version"] != row["target_version"]:
            continue
        reply = next((item for item in accepted_replies if item.get("run_id") == row["run_id"]
                      and item.get("turn_id") == row["turn_id"]
                      and item.get("receipt_id") == row["receipt_id"]), None)
        if reply is None:
            continue
        stored = usage.record_typed_outcome(conn, scope, target_kind=row["target_kind"],
            target_id=row["target_id"], target_version=row["target_version"], request_id=row["request_id"],
            run_id=row["run_id"], turn_id=row["turn_id"], receipt_id=row["receipt_id"],
            outcome=row["outcome"], basis=row["basis"], evidence_ref=row["evidence_ref"],
            accepted_reply=reply["content"], evidence_excerpt=row["excerpt"])
        if stored["status"] == "recorded":
            memory_usage_count += 1
    return {"legacy_assessments": legacy_results, "memory_usage_count": memory_usage_count,
            "cached_memory_count": cached_count}
