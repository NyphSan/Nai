"""Short, scope-bound decision/outcome rows in a caller-owned ledger database."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
import sqlite3
from typing import Any, Mapping

_CHOICES = {"reply", "silent", "task", "continue_learning", "stop_learning"}
_WILLINGNESS = {"willing", "reluctant", "unwilling", "undecided"}
_OUTCOME_ALIASES = {"receiptId": "receipt_id", "taskId": "task_id", "resultRef": "result_ref",
                    "messageId": "message_id", "attemptId": "attempt_id", "sentNow": "sent_now",
                    "sendState": "send_state"}
_OUTCOME_FIELDS = {"status", "effect", "receipt_id", "task_id", "result_ref", "message_id", "attempt_id", "sent_now", "send_state", "runId", "sourceTaskRef"}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if value and len(value) <= limit and not _CONTROL.search(value) else None


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _scope(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise ValueError("brain_outcome_scope_invalid")
    channel = _text(value.get("channel"), 32)
    session = _text(value.get("session_id", value.get("sessionId")), 160)
    conversation = _text(value.get("conversation_id", value.get("conversationId")), 160)
    if not channel or not session or not conversation:
        raise ValueError("brain_outcome_scope_incomplete")
    return {"channel": channel, "session_id": session, "conversation_id": conversation}


def _decision(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) - {"attention", "stance", "willingness", "choice", "basis_source_ids", "self_activity"}:
        raise ValueError("brain_outcome_decision_invalid")
    attention, stance = _text(value.get("attention"), 160), _text(value.get("stance"), 160)
    willingness, choice, refs = value.get("willingness"), value.get("choice"), value.get("basis_source_ids")
    if (not attention or not stance or willingness not in _WILLINGNESS or choice not in _CHOICES
            or not isinstance(refs, list) or len(refs) > 8
            or any(not _text(ref, 160) for ref in refs) or len(set(refs)) != len(refs)):
        raise ValueError("brain_outcome_decision_invalid")
    result = {"attention": attention, "stance": stance, "willingness": willingness,
              "choice": choice, "basis_source_ids": [ref.strip() for ref in refs]}
    if "self_activity" in value:
        activity = value.get("self_activity")
        kinds = {"continue_question", "curiosity", "explore", "draw", "rest", "wait"}
        if (not isinstance(activity, Mapping) or set(activity) != {"kind", "focus", "reason"}
                or not isinstance(activity.get("kind"), str) or activity.get("kind") not in kinds
                or not _text(activity.get("focus"), 160)
                or not _text(activity.get("reason"), 160)):
            raise ValueError("brain_outcome_decision_invalid")
        result["self_activity"] = {"kind": activity["kind"], "focus": _text(activity["focus"], 160),
                                    "reason": _text(activity["reason"], 160)}
    return result


def _outcome(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or any(key not in _OUTCOME_FIELDS and key not in _OUTCOME_ALIASES for key in value):
        raise ValueError("brain_outcome_result_invalid")
    result: dict[str, Any] = {}
    for input_key, item_value in value.items():
        key = _OUTCOME_ALIASES.get(input_key, input_key)
        if key in result:
            raise ValueError("brain_outcome_result_invalid")
        if key == "sent_now":
            if type(item_value) is not bool:
                raise ValueError("brain_outcome_result_invalid")
            result[key] = item_value
        else:
            item = _text(item_value, 240 if key == "effect" else 200 if key == "sourceTaskRef" else 160)
            if not item:
                raise ValueError("brain_outcome_result_invalid")
            result[key] = item
    if not result.get("status"):
        raise ValueError("brain_outcome_result_invalid")
    return result


def _time(value: Any) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("brain_outcome_time_invalid")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("brain_outcome_time_invalid") from exc
    if parsed.tzinfo is None:
        raise ValueError("brain_outcome_time_invalid")
    return parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def ensure_brain_outcome_schema(conn: sqlite3.Connection) -> None:
    """Create the table only in the existing connection explicitly passed by caller."""
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("brain_outcome_db_invalid")
    conn.execute("""CREATE TABLE IF NOT EXISTS nai_brain_outcomes(
        channel TEXT NOT NULL,session_id TEXT NOT NULL,conversation_id TEXT NOT NULL,
        action_id TEXT NOT NULL,decision_json TEXT NOT NULL,action TEXT NOT NULL,
        outcome_json TEXT NOT NULL,recorded_at TEXT NOT NULL,payload_sha256 TEXT NOT NULL,
        PRIMARY KEY(channel,session_id,conversation_id,action_id))""")


def record_brain_outcome(conn: sqlite3.Connection, payload: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(payload, Mapping):
        raise ValueError("brain_outcome_payload_invalid")
    scope = _scope(payload.get("scope"))
    decision = _decision(payload.get("decision"))
    outcome = _outcome(payload.get("outcome"))
    action = _text(payload.get("action"), 64)
    action_id = _text(payload.get("actionId", payload.get("action_id")), 160)
    recorded_at = _time(payload.get("recordedAt", payload.get("recorded_at")))
    if not action or not action_id:
        raise ValueError("brain_outcome_action_invalid")
    ensure_brain_outcome_schema(conn)
    decision_json, outcome_json = _canonical(decision), _canonical(outcome)
    payload_hash = hashlib.sha256(_canonical([scope, decision_json, action, outcome_json]).encode("utf-8")).hexdigest()
    cursor = conn.execute("""INSERT INTO nai_brain_outcomes
        (channel,session_id,conversation_id,action_id,decision_json,action,outcome_json,recorded_at,payload_sha256)
        VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(channel,session_id,conversation_id,action_id) DO NOTHING""",
        (scope["channel"], scope["session_id"], scope["conversation_id"], action_id,
         decision_json, action, outcome_json, recorded_at, payload_hash))
    row = conn.execute("""SELECT payload_sha256,recorded_at FROM nai_brain_outcomes
        WHERE channel=? AND session_id=? AND conversation_id=? AND action_id=?""",
        (scope["channel"], scope["session_id"], scope["conversation_id"], action_id)).fetchone()
    if row is None or row[0] != payload_hash:
        raise ValueError("brain_outcome_conflict")
    return {"status": "recorded" if cursor.rowcount == 1 else "idempotent",
            "action_id": action_id, "recorded_at": row[1]}


def _table_exists_readonly(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nai_brain_outcomes'").fetchone()
    return row is not None


def _read_rows(conn: sqlite3.Connection, scope_value: Mapping[str, Any], limit: int) -> list[dict[str, Any]]:
    scope = _scope(scope_value)
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("brain_outcome_limit_invalid")
    if not _table_exists_readonly(conn):
        return []
    rows = conn.execute("""SELECT action_id,decision_json,action,outcome_json,recorded_at
        FROM nai_brain_outcomes WHERE channel=? AND session_id=? AND conversation_id=?
        ORDER BY recorded_at DESC,action_id DESC LIMIT ?""",
        (scope["channel"], scope["session_id"], scope["conversation_id"], limit)).fetchall()
    return [{"action_id": row[0], "decision": json.loads(row[1]), "action": row[2],
             "outcome": json.loads(row[3]), "recorded_at": row[4]} for row in rows]


def list_brain_outcomes(conn: sqlite3.Connection, scope: Mapping[str, Any], limit: int = 50) -> list[dict[str, Any]]:
    """Read only rows from the exact supplied scope. Missing schema means no rows."""
    return _read_rows(conn, scope, limit)


def latest_brain_outcome(conn: sqlite3.Connection, scope: Mapping[str, Any]) -> dict[str, Any] | None:
    rows = _read_rows(conn, scope, 1)
    return rows[0] if rows else None
