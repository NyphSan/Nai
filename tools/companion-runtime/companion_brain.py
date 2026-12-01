"""Bounded, source-linked projection for the companion's in-turn decisions.

This module never reads memory or persists decisions. Hosts pass already-authorized
source projections; callers persist a brief decision and the actual outcome in the
existing receipt/event record.
"""
from __future__ import annotations

import json
from itertools import islice
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = "nai-brain-context-v1"
CHOICES = ("reply", "silent", "task", "continue_learning", "stop_learning")
WILLINGNESS = ("willing", "reluctant", "unwilling", "undecided")
_OWNERS = {"nai", "master", "speaker", "shared"}
_TEMPORAL = {"stable", "current", "commitment"}
_MAX_TEXT = 320
_MAX_ITEMS = 8
_FAMILY_ORDER = ("character", "interest", "relationship", "commitment", "mood")
_FAMILY_KINDS = {
    "character": {"character", "persona", "public_character", "role", "role_card"},
    "interest": {"interest", "own_interest", "curiosity"},
    "relationship": {"relationship", "relationship_context", "speaker_relationship"},
    "commitment": {"commitment", "pending_task", "unfinished_task", "task", "promise"},
    "mood": {"daily_mood", "current_mood", "mood"},
}


def _text(value: Any, limit: int = _MAX_TEXT) -> str | None:
    if not isinstance(value, str):
        return None
    clean = " ".join(value.split())
    return clean[:limit] if clean else None


def _scope(scene: Mapping[str, Any]) -> dict[str, str]:
    channel = scene.get("channel", scene.get("kind", scene.get("conversation_kind")))
    conversation = (scene.get("conversation_id") or scene.get("conversationId")
                    or scene.get("group_id") or scene.get("groupId")
                    or scene.get("peer_id") or scene.get("peerId"))
    session = scene.get("session_id", scene.get("sessionId"))
    result: dict[str, str] = {}
    if isinstance(channel, str) and channel:
        result["channel"] = channel
    if isinstance(session, (str, int)) and str(session):
        result["session_id"] = str(session)
    if isinstance(conversation, (str, int)) and str(conversation):
        result["conversation_id"] = str(conversation)
    return result


def _matches_scope(row: Mapping[str, Any], scope: Mapping[str, str]) -> bool:
    source_scope = row.get("scope")
    if row.get("visibility") == "public" or isinstance(source_scope, Mapping) and source_scope.get("visibility") == "public":
        return True
    if not isinstance(source_scope, Mapping) or not all(key in scope for key in ("channel", "conversation_id")):
        return False
    if not all(key in source_scope for key in ("channel", "conversation_id")):
        return False
    if any(str(source_scope[key]) != scope[key] for key in ("channel", "conversation_id")):
        return False
    if source_scope.get("session_id") is not None and scope.get("session_id") is not None:
        if str(source_scope["session_id"]) != scope["session_id"]:
            return False
    return all(key in source_scope for key in ("channel", "conversation_id") if key in scope)


def _project_source(row: Any, scope: Mapping[str, str]) -> dict[str, Any] | None:
    if not isinstance(row, Mapping):
        return None
    source_id = row.get("source_id", row.get("sourceId", row.get("id")))
    if not isinstance(source_id, (str, int)) or not str(source_id).strip():
        return None
    owner = row.get("owner")
    kind = row.get("kind")
    temporal = row.get("temporal")
    if owner not in _OWNERS or not isinstance(kind, str) or not kind.strip() or temporal not in _TEMPORAL:
        return None
    if not _matches_scope(row, scope):
        return None
    if scope.get("channel") == "group" and row.get("owner_private") is True:
        return None
    text = _text(row.get("text"))
    if scope.get("channel") == "group" and kind in {"mood", "daily_mood", "current_mood"}:
        level = row.get("public_mood_level")
        local_date = _text(row.get("local_date"), 24)
        if not isinstance(level, (str, int, float)) or local_date is None:
            return None
        text = f"奈的公开当下心情级别：{level}（{local_date}）"
    if text is None:
        return None
    result: dict[str, Any] = {
        "source_id": str(source_id), "kind": kind.strip()[:64], "owner": owner,
        "attribution": _text(row.get("attribution"), 100) or owner,
        "text": text, "temporal": temporal,
        "scope": dict(row.get("scope")) if isinstance(row.get("scope"), Mapping) else {"visibility": "public"},
    }
    revision = row.get("revision")
    if isinstance(revision, (str, int)) and str(revision):
        result["revision"] = revision
    return result


def _has_valid_group_inbound(scene: Mapping[str, Any], scope: Mapping[str, str]) -> bool:
    raw_current = scene.get("current_source_id")
    if scope.get("channel") != "group" or not isinstance(scene.get("messages"), list):
        return False
    if not ((isinstance(raw_current, str) or type(raw_current) is int) and str(raw_current).strip()):
        return False
    for message in scene["messages"][-8:]:
        if not isinstance(message, Mapping) or message.get("role") != "user":
            continue
        source_id = message.get("sourceId", message.get("source_id", message.get("id", message.get("message_id"))))
        if (isinstance(source_id, (str, int)) and type(source_id) is not bool
                and str(source_id) == str(raw_current) and _text(message.get("content")) is not None):
            return True
    return False


def _current_messages(scene: Mapping[str, Any], scope: Mapping[str, str]) -> list[dict[str, Any]]:
    messages = scene.get("messages")
    if not isinstance(messages, list):
        return []
    rows: list[dict[str, Any]] = []

    def add(message: Mapping[str, Any], kind: str) -> None:
        source_id = message.get("sourceId", message.get("source_id", message.get("id", message.get("message_id"))))
        content = _text(message.get("content"))
        if not isinstance(source_id, (str, int)) or not str(source_id).strip() or content is None:
            return
        speaker = message.get("sender_id", message.get("senderId"))
        rows.append({"source_id": str(source_id), "kind": kind,
                     "owner": "speaker" if message.get("role") == "user" else "nai",
                     "attribution": str(speaker) if speaker is not None else str(message.get("role")),
                     "text": content, "temporal": "current", "scope": dict(scope)})

    raw_current = scene.get("current_source_id")
    has_current_id = (isinstance(raw_current, str) or type(raw_current) is int) and bool(str(raw_current).strip())
    recent = [message for message in messages[-8:]
              if isinstance(message, Mapping) and message.get("role") in {"user", "assistant"}]
    current_index = -1
    if scope.get("channel") == "group" and has_current_id:
        current_index = next((i for i, message in enumerate(recent)
                              if message.get("role") == "user" and str(message.get(
                                  "sourceId", message.get("source_id", message.get("id", message.get("message_id")))))
                              == str(raw_current)), -1)
    if scope.get("channel") != "group" or current_index < 0:
        for message in messages[-2:]:
            if isinstance(message, Mapping) and message.get("role") in {"user", "assistant"}:
                add(message, "current_message")
        return rows

    add(recent[current_index], "current_message")
    last_self_index = next((i for i in range(current_index - 1, -1, -1)
                            if recent[i].get("role") == "assistant"), -1)
    own_messages = [message for message in recent[:current_index]
                    if message.get("role") == "assistant"]
    for message in reversed(own_messages[-2:]):
        add(message, "recent_self_reply")
    peers = [message for message in recent[last_self_index + 1:current_index]
             if message.get("role") == "user"]
    for message in reversed(peers):
        add(message, "recent_peer_message")
    return rows


def _current_tool_events(scene: Mapping[str, Any], scope: Mapping[str, str]) -> list[dict[str, Any]]:
    events = scene.get("tool_events")
    if not isinstance(events, list):
        return []
    rows: list[dict[str, Any]] = []
    for row in events[-2:]:
        if not isinstance(row, Mapping):
            continue
        source_id = row.get("source_id", row.get("sourceId"))
        if not isinstance(source_id, (str, int)):
            continue
        try:
            event = json.loads(row.get("content", ""))
        except (ValueError, TypeError):
            continue
        if not isinstance(event, Mapping) or event.get("event") not in {
                "task_result", "task_preview_experience", "heartbeat", "mood_wake"}:
            continue
        result = event.get("result") if isinstance(event.get("result"), Mapping) else {}
        parts = [f"事件 {event['event']}"]
        for key in ("task_id", "result_id"):
            if isinstance(event.get(key), str):
                parts.append(f"{key} {event[key][:96]}")
        for key in ("kind", "status", "outcome", "code", "effect_certainty", "failure_stage"):
            if isinstance(result.get(key), str):
                parts.append(f"{key} {result[key][:96]}")
        for key in ("summary", "text", "role_observation"):
            if isinstance(result.get(key), str) and result[key].strip():
                parts.append(f"{key} {result[key].strip()[:120]}")
        rows.append({"source_id": str(source_id), "kind": "task_result", "owner": "nai",
                     "attribution": "current_tool_event", "text": "；".join(parts)[:320],
                     "temporal": "current", "scope": dict(scope)})
    return rows


def _select_evidence(rows: list[dict[str, Any]], limit: int,
                     prioritize_group_dialogue: bool = False) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    used: set[str] = set()
    if prioritize_group_dialogue:
        for kind in ("current_message", "recent_self_reply"):
            row = next((item for item in rows if item["source_id"] not in used and item["kind"] == kind), None)
            if row is not None and len(selected) < limit:
                selected.append(row)
                used.add(row["source_id"])
    # Reserve a slot for each explicitly typed core family before filling extras.
    for family in _FAMILY_ORDER:
        kinds = _FAMILY_KINDS[family]
        row = next((item for item in rows if item["source_id"] not in used and item["kind"] in kinds), None)
        if row is not None and len(selected) < limit:
            selected.append(row)
            used.add(row["source_id"])
    if prioritize_group_dialogue:
        for kind in ("recent_self_reply", "recent_peer_message"):
            row = next((item for item in rows if item["source_id"] not in used and item["kind"] == kind), None)
            if row is not None and len(selected) < limit:
                selected.append(row)
                used.add(row["source_id"])
    for row in rows:
        if len(selected) >= limit:
            break
        if row["source_id"] not in used:
            selected.append(row)
            used.add(row["source_id"])
    return selected


def build_brain_context(scene: Mapping[str, Any], sources: Sequence[Mapping[str, Any]] | None = None,
                        contract: Mapping[str, Any] | None = None, *, max_evidence: int = _MAX_ITEMS) -> dict[str, Any]:
    """Build a bounded context from host-projected sources and the current scene only."""
    if not isinstance(scene, Mapping):
        raise TypeError("scene_must_be_mapping")
    if type(max_evidence) is not int or not 1 <= max_evidence <= _MAX_ITEMS:
        raise ValueError("max_evidence_invalid")
    scope = _scope(scene)
    supplied = sources
    brain = scene.get("brain_context")
    if supplied is None:
        supplied = brain.get("evidence", []) if isinstance(brain, Mapping) else []
    if not isinstance(supplied, Sequence) or isinstance(supplied, (str, bytes)):
        supplied = []
    projected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in [*_current_messages(scene, scope), *_current_tool_events(scene, scope),
                *islice(supplied, max_evidence * 4)]:
        item = _project_source(row, scope)
        if item is None or item["source_id"] in seen:
            continue
        projected.append(item)
        seen.add(item["source_id"])
    constraints_input = contract
    if constraints_input is None:
        constraints_input = brain.get("decision_contract") if isinstance(brain, Mapping) else None
    if not isinstance(constraints_input, Mapping):
        constraints_input = {}
    raw_constraints = constraints_input.get("constraints", {})
    if not isinstance(raw_constraints, Mapping):
        raw_constraints = {}
    constraints = {name: raw_constraints.get(name) is True for name in
                   ("mandatory_receipt", "explicit_request", "urgent", "direct_question")}
    constraints["self_activity_required"] = raw_constraints.get("self_activity_required") is True
    raw_choices = constraints_input.get("choices", CHOICES)
    choices = [choice for choice in CHOICES if isinstance(raw_choices, (list, tuple)) and choice in raw_choices]
    if not choices:
        choices = list(CHOICES)
    return {"schema_version": SCHEMA_VERSION, "scope": scope,
            **({"brain_mode": _text(scene.get("brain_mode"), 40)} if _text(scene.get("brain_mode"), 40) else {}),
        "evidence": _select_evidence(projected, max_evidence, _has_valid_group_inbound(scene, scope)),
            "decision_contract": {"choices": choices, "constraints": constraints}}


def validate_brain_decision(decision: Any, context: Any, action: str | None = None) -> dict[str, Any]:
    """Validate compact decision shape, cited sources, hard constraints and optional action fit."""
    errors: list[str] = []
    if not isinstance(context, Mapping) or context.get("schema_version") != SCHEMA_VERSION:
        return {"ok": False, "errors": ["context_invalid"], "decision": None}
    if not isinstance(decision, Mapping):
        return {"ok": False, "errors": ["decision_invalid"], "decision": None}
    attention, stance, willingness, choice = (decision.get(key) for key in ("attention", "stance", "willingness", "choice"))
    activity = decision.get("self_activity")
    if _text(attention, 160) is None: errors.append("attention_invalid")
    if _text(stance, 160) is None: errors.append("stance_invalid")
    if willingness not in WILLINGNESS: errors.append("willingness_invalid")
    contract = context.get("decision_contract", {})
    allowed = contract.get("choices", CHOICES) if isinstance(contract, Mapping) else CHOICES
    if choice not in CHOICES or choice not in allowed: errors.append("choice_invalid")
    refs = decision.get("basis_source_ids")
    if not isinstance(refs, list) or len(refs) > _MAX_ITEMS or any(not isinstance(ref, str) or not ref for ref in refs):
        errors.append("basis_source_ids_invalid")
        refs = []
    evidence = context.get("evidence", [])
    valid_ids = {row.get("source_id") for row in evidence if isinstance(row, Mapping)} if isinstance(evidence, list) else set()
    if any(ref not in valid_ids for ref in refs): errors.append("basis_source_unknown")
    if len(set(refs)) != len(refs): errors.append("basis_source_duplicate")
    constraints = contract.get("constraints", {}) if isinstance(contract, Mapping) else {}
    if not isinstance(constraints, Mapping): constraints = {}
    activity_kinds = {"continue_question", "curiosity", "explore", "draw", "rest", "wait"}
    if constraints.get("self_activity_required") is True or activity is not None:
        if (not isinstance(activity, Mapping) or set(activity) != {"kind", "focus", "reason"}
                or not isinstance(activity.get("kind"), str) or activity.get("kind") not in activity_kinds
                or not isinstance(activity.get("focus"), str) or len(activity.get("focus", "").strip()) > 160
                or not isinstance(activity.get("reason"), str) or len(activity.get("reason", "").strip()) > 160
                or _text(activity.get("focus"), 160) is None
                or _text(activity.get("reason"), 160) is None):
            errors.append("self_activity_invalid")
        elif constraints.get("self_activity_required") is not True:
            errors.append("self_activity_not_allowed")
    if constraints.get("mandatory_receipt") is True and choice not in {"reply", "task"}:
        errors.append("mandatory_receipt_suppressed")
    if any(constraints.get(flag) is True for flag in ("explicit_request", "urgent", "direct_question")) \
            and choice in {"silent", "continue_learning", "stop_learning"}:
        errors.append("required_interaction_suppressed")
    if action is not None:
        action_map = {"reply": {"reply"}, "silent": {"silent", "close"}, "task": {"task", "start_task"},
                      "continue_learning": {"continue_learning", "continue", "learn"},
                      "stop_learning": {"stop_learning", "stop", "no_interest", "no_new_learning"}}
        if choice in action_map and action not in action_map[choice]: errors.append("choice_action_mismatch")
    normalized = {"attention": _text(attention, 160), "stance": _text(stance, 160),
                  "willingness": willingness if willingness in WILLINGNESS else None,
                  "choice": choice if choice in CHOICES else None, "basis_source_ids": list(refs)}
    if isinstance(activity, Mapping):
        normalized["self_activity"] = {"kind": activity.get("kind"),
            "focus": _text(activity.get("focus"), 160), "reason": _text(activity.get("reason"), 160)}
    return {"ok": not errors, "errors": errors, "decision": normalized if not errors else None}
