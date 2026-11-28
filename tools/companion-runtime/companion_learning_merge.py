"""Read-only projections for duplicate learning receipts and activity summaries.

This module never writes to the learning catalog. Callers keep immutable source
events in the existing catalog/outbox and use this projection for display.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from typing import Any


_SUCCESS = {"complete", "completed", "ok", "success", "succeeded"}
_FAILURE = {"error", "failed", "failure", "refused", "timeout"}


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _outcome(value: Any) -> str | None:
    text = _text(value)
    if text is None:
        return None
    lowered = text.casefold()
    if lowered in _SUCCESS:
        return "success"
    if lowered in _FAILURE:
        return "failure"
    return lowered


def _sha256(value: Any) -> str | None:
    text = _text(value)
    return text.casefold() if text and re.fullmatch(r"[0-9a-fA-F]{64}", text) else None


def _get(record: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        value = record.get(name)
        if value is not None and value != "":
            return value
    return None


def _resolve(record: Mapping[str, Any], resolver: Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None) -> dict[str, Any]:
    resolved = dict(record)
    if resolver is None:
        return resolved
    try:
        extra = resolver(record)
    except (KeyError, LookupError, OSError, ValueError, TypeError):
        extra = None
    if isinstance(extra, Mapping):
        # Explicit fields on the supplied row win over a lookup projection.
        resolved = {**extra, **resolved}
    return resolved


def _receipt_key(record: Mapping[str, Any]) -> tuple[str, ...] | None:
    event_id = _text(_get(record, "event_id", "source_event_id"))
    source_hash = _text(_get(record, "source_hash", "event_hash"))
    scope = _text(_get(record, "scope_key", "scope_id", "scope"))
    task = _text(_get(record, "task_id", "parent_task_id"))
    result_identity = _result_identity(record)
    action = _text(_get(record, "action", "action_kind", "tool_action"))
    outcome = _outcome(_get(record, "outcome", "result", "status"))
    if event_id and source_hash:
        return ("event", scope or "", event_id, source_hash, task or "",
                _stable_json(result_identity) if result_identity else "", action or "", outcome or "")
    record_id = _text(_get(record, "record_id", "receipt_id"))
    if record_id:
        return ("record", record_id)
    return None


def _correction(record: Mapping[str, Any]) -> bool:
    if record.get("is_correction") is True or isinstance(record.get("correction"), Mapping):
        return True
    if _text(_get(record, "correction_event_id", "supersedes_event_id", "correction_of")):
        return True
    return _text(_get(record, "record_kind", "event_kind", "action_kind")) in {
        "correction", "user_correction", "experience_correct"
    }


def _fingerprint(record: Mapping[str, Any]) -> tuple[tuple[str, ...] | None, str | None]:
    if _correction(record):
        return None, "correction_is_a_distinct_learning_event"

    scope = _text(_get(record, "scope_key", "scope_id", "scope"))
    task = _text(_get(record, "task_id", "parent_task_id"))
    action = _text(_get(record, "action", "action_kind", "tool_action"))
    outcome = _outcome(_get(record, "outcome", "result", "status"))

    artifact_hash = _sha256(_get(record, "artifact_sha256", "result_sha256", "output_sha256", "artifact_hash"))
    artifact_id = _text(_get(record, "artifact_id", "result_id"))
    version = _text(_get(record, "artifact_version", "result_version", "version"))
    if not scope or not task or not action or not outcome:
        return None, "missing_scope_task_action_or_outcome"
    if artifact_hash:
        result_identity = ("sha256", artifact_hash.casefold())
    elif artifact_id and version:
        result_identity = ("artifact_version", artifact_id, version)
    else:
        return None, "missing_stable_artifact_version"
    return ("task", scope, task, *result_identity, action.casefold(), outcome), None


def _result_identity(record: Mapping[str, Any]) -> tuple[str, ...] | None:
    digest = _sha256(_get(record, "artifact_sha256", "result_sha256", "output_sha256", "artifact_hash"))
    if digest:
        return ("sha256", digest.casefold())
    artifact_id = _text(_get(record, "artifact_id", "result_id"))
    version = _text(_get(record, "artifact_version", "result_version", "version"))
    if artifact_id and version:
        return ("artifact_version", artifact_id, version)
    task = _text(_get(record, "task_id", "parent_task_id"))
    if task and version:
        return ("task_version", task, version)
    return None


def _source_refs(record: Mapping[str, Any]) -> list[Any]:
    refs = record.get("source_refs")
    if isinstance(refs, list):
        return refs
    refs = record.get("evidence_refs")
    if isinstance(refs, list):
        return refs
    event_id = _text(_get(record, "event_id", "source_event_id"))
    source_hash = _text(_get(record, "source_hash", "event_hash"))
    return [{"event_id": event_id, "source_hash": source_hash}] if event_id or source_hash else []


def _display_id(record: Mapping[str, Any], index: int) -> str:
    return _text(_get(record, "record_id", "receipt_id", "event_id", "source_event_id")) or f"row:{index}"


def _group_id(key: tuple[str, ...]) -> str:
    digest = hashlib.sha256(_stable_json(key).encode("utf-8")).hexdigest()[:20]
    return f"merge:{digest}"


def _unique_receipts(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    seen: set[tuple[str, ...]] = set()
    kept: list[dict[str, Any]] = []
    replays = 0
    for row in rows:
        key = _receipt_key(row["record"])
        if key is not None and key in seen:
            replays += 1
            continue
        if key is not None:
            seen.add(key)
        kept.append(row)
    return kept, replays


def project_learning_experiences(
    records: Iterable[Mapping[str, Any]],
    *,
    resolve_event: Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Return strict duplicate groups and a separate category-only activity view.

    `records` should be bounded rows from the existing experience catalog. A
    resolver may join stable event/task/artifact metadata from an existing
    source; unresolved legacy rows remain uncertain and are never merged by
    prose similarity. The function is pure and safe to retry concurrently.
    """
    rows: list[dict[str, Any]] = []
    for index, source in enumerate(records):
        if not isinstance(source, Mapping):
            continue
        record = _resolve(source, resolve_event)
        rows.append({"index": index, "record": record, "record_id": _display_id(record, index)})

    rows, replay_receipt_count = _unique_receipts(rows)
    strict: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    activity: dict[str, list[dict[str, Any]]] = defaultdict(list)
    uncertain: list[dict[str, Any]] = []

    for row in rows:
        record = row["record"]
        key, reason = _fingerprint(record)
        if key is not None:
            strict[key].append(row)
        else:
            uncertain.append({"record_id": row["record_id"], "reason": reason})

        category = _text(_get(record, "activity_category", "tool_category", "tool_name", "activity_kind"))
        if category:
            activity[category.casefold()].append(row)

    reliable_groups: list[dict[str, Any]] = []
    duplicate_groups: list[dict[str, Any]] = []
    for key, members in sorted(strict.items(), key=lambda item: _stable_json(item[0])):
        source_refs = [ref for member in members for ref in _source_refs(member["record"])]
        result_ids = {_result_identity(member["record"]) for member in members}
        known_results = {item for item in result_ids if item is not None}
        group = {
            "group_id": _group_id(key),
            "basis": "task_artifact_action_outcome",
            "record_ids": [member["record_id"] for member in members],
            "source_refs": source_refs,
            "receipt_count": len(members),
            "unique_result_count": len(known_results),
            "unknown_result_count": sum(1 for member in members if _result_identity(member["record"]) is None),
        }
        reliable_groups.append(group)
        if len(members) > 1:
            duplicate_groups.append(group)

    activity_groups: list[dict[str, Any]] = []
    for category, members in sorted(activity.items()):
        result_ids = {_result_identity(member["record"]) for member in members}
        known_results = {item for item in result_ids if item is not None}
        activity_groups.append({
            "category": category,
            "record_ids": [member["record_id"] for member in members],
            "source_refs": [ref for member in members for ref in _source_refs(member["record"])],
            "receipt_count": len(members),
            "unique_result_count": len(known_results),
            "unknown_result_count": sum(1 for member in members if _result_identity(member["record"]) is None),
            "is_activity_summary_only": True,
        })

    all_result_ids = {_result_identity(row["record"]) for row in rows}
    # A same-category rollup is never represented as a strict duplicate group.
    return {
        "schema": "companion-learning-merge-v1",
        "receipt_count": len(rows),
        "replay_receipt_count": replay_receipt_count,
        "unique_learning_count": len(reliable_groups) + len(uncertain),
        "unique_result_count": len({item for item in all_result_ids if item is not None}),
        "unknown_result_count": sum(1 for row in rows if _result_identity(row["record"]) is None),
        "reliable_groups": reliable_groups,
        "duplicate_groups": duplicate_groups,
        "activity_groups": activity_groups,
        "uncertain": uncertain,
    }


# Short alias for callers that prefer a verb focused on projection.
merge_experiences = project_learning_experiences
