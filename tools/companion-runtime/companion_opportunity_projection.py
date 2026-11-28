"""Project existing heartbeat claims, role receipts, and scheduler state."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Mapping


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _event_ref(value: Mapping[str, Any]) -> str | None:
    for key in ("event_id", "source_task_ref", "task_ref", "request_id"):
        candidate = value.get(key)
        if not isinstance(candidate, str):
            continue
        if key == "source_task_ref" and candidate.startswith("heartbeat:"):
            candidate = candidate.removeprefix("heartbeat:")
        elif key == "task_ref" and candidate.startswith("heartbeat:"):
            candidate = candidate.removeprefix("heartbeat:")
        if candidate.startswith("nai-heartbeat-"):
            return candidate
    return None


def _aware_time(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if parsed.tzinfo is not None else None


def _unique_records(records: Iterable[Any], event_id: str) -> list[Mapping[str, Any]]:
    return [record for record in records
            if isinstance(record, Mapping) and _event_ref(record) == event_id]


def _action_rows(receipt: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    for key in ("actor_actions", "actions"):
        rows = receipt.get(key)
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, Mapping)]
    return []


def _role_choice(receipts: list[Mapping[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """Return only choices directly supported by closed role-turn receipts."""
    actions: dict[str, dict[str, Any]] = {}
    explicit_silence = False
    explicit_fault = False
    for receipt in receipts:
        if receipt.get("status") in {"failed", "error", "unknown"} or receipt.get("generation_error"):
            explicit_fault = True
        closed = receipt.get("turn_closed") is True
        for row in _action_rows(receipt):
            kind, status = row.get("kind"), row.get("status")
            action_id = row.get("action_id")
            completed = ((kind == "reply" and status == "accepted")
                         or (kind == "start_task" and status in {"queued", "started", "accepted"}))
            if completed and isinstance(action_id, str) and action_id:
                actions.setdefault(action_id, {"action_id": action_id, "kind": kind, "status": status})
            if closed and kind == "close" and status == "silent":
                explicit_silence = True

    unique_actions = list(actions.values())
    if unique_actions:
        return "acted", unique_actions
    if explicit_silence:
        return "role_silent", unique_actions
    if explicit_fault:
        return "fault", unique_actions
    return "not_observed", unique_actions


def project_heartbeat_opportunity(
    event_id: str,
    *,
    claim_attempts: Iterable[Any] = (),
    queue_attempts: Iterable[Any] = (),
    role_receipts: Iterable[Any] = (),
    scheduler: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge existing observations for one event without writing or inferring missing facts.

    Repeated callbacks and claim attempts collapse by ``event_id``. An absent role
    receipt remains ``not_observed``; it is never presented as the role choosing silence.
    """
    if not isinstance(event_id, str) or not event_id.startswith("nai-heartbeat-"):
        raise ValueError("event_id must be a nai-heartbeat event")

    claims = _unique_records(claim_attempts, event_id)
    queue_rows = list(queue_attempts)
    queued = _unique_records(queue_rows, event_id)
    receipts = _unique_records(role_receipts, event_id)
    successful_claims = [row for row in claims if row.get("claimed") is True]
    reasons = []
    for row in claims:
        reason = row.get("reason")
        if row.get("claimed") is False and isinstance(reason, str) and reason not in reasons:
            reasons.append(reason)
    for row in queue_rows:
        if isinstance(row, Mapping) and _event_ref(row) == event_id:
            reason = row.get("reason")
            if row.get("status") in {"skipped", "refused", "failed"} and isinstance(reason, str) and reason not in reasons:
                reasons.append(reason)

    choice, actions = _role_choice(receipts)
    schedule = _mapping(scheduler)
    next_time = next((_aware_time(schedule.get(key)) for key in
                      ("next_opportunity_at", "next_check_at", "next_at", "nextHeartbeatAt")
                      if _aware_time(schedule.get(key)) is not None), None)
    if len(successful_claims) > 1:
        claim_state = "conflict"
    elif successful_claims:
        claim_state = "claimed"
    elif claims:
        claim_state = "skipped"
    else:
        claim_state = "not_observed"

    return {
        "event_id": event_id,
        "claim_state": claim_state,
        "claim_attempt_count": len(claims),
        "successful_claim_count": len(successful_claims),
        "duplicate_attempt_count": sum(1 for row in claims if row.get("reason") == "duplicate"),
        "skip_reasons": reasons,
        "queue_attempt_count": len(queued),
        "role_choice": choice,
        "actions": actions,
        "next_opportunity_at": next_time,
        "next_opportunity_state": "observed" if next_time else "unknown",
    }
