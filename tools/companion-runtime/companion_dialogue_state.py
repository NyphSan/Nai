"""Read-only projection of existing persistent state for ordinary dialogue."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


VALID_KINDS = {"group", "private"}
MAX_CONVERSATION_ID = 128


def _public_habits():
    from companion_persona_core import ROLE_CARD_PATH

    source = ROLE_CARD_PATH.with_name("dialogue-habits.json")
    try:
        if source.resolve(strict=True) != source or source.stat().st_size > 4096:
            return []
        payload = json.loads(source.read_bytes())
        if (payload.get("schema") != "nai-dialogue-habits-v1" or payload.get("subject") != "nai"
                or payload.get("visibility") != "public_self"
                or type(payload.get("revision")) is not int or payload["revision"] < 1
                or not re.fullmatch(r"NAI-CONTEXT-PERSONALITY-\d{8}/v\d+", payload.get("approval", ""))
                or not isinstance(payload.get("habits"), list) or len(payload["habits"]) > 3):
            return []
        return [{"id": row["id"], "text": row["text"], "revision": payload["revision"]}
                for row in payload["habits"] if isinstance(row, dict)
                and re.fullmatch(r"[a-z][a-z0-9-]{0,39}", row.get("id", ""))
                and isinstance(row.get("text"), str) and 0 < len(row["text"]) <= 160
                and all(ord(char) >= 32 for char in row["text"])]
    except (OSError, ValueError, AttributeError, TypeError):
        return []


def read_dialogue_state(root: str | Path, *, kind: str, conversation_id: str,
                        scope: dict[str, str] | None = None, situation: str = "") -> dict[str, Any]:
    """Project exact owner-private sources. Other routes have no public state source."""
    if kind not in VALID_KINDS:
        raise ValueError("dialogue_state_kind_invalid")
    if (not isinstance(conversation_id, str) or not conversation_id
            or len(conversation_id) > MAX_CONVERSATION_ID
            or not conversation_id.strip()):
        raise ValueError("dialogue_state_conversation_invalid")
    if not isinstance(root, (str, Path)):
        raise ValueError("dialogue_state_root_invalid")

    result = {
        "scope": {"kind": kind, "conversation_id": conversation_id},
        "mood": None,
        "interest": None,
        "tendencies": [],
        "state": "unknown",
    }
    if scope is not None:
        from companion_growth_store import normalize_scope
        normalize_scope(scope)
        if scope["kind"] != kind or scope["conversationId"] != conversation_id:
            raise ValueError("dialogue_state_scope_mismatch")
        try:
            from companion_persona_self import read_persona_self
            acquired = read_persona_self(root, scope, str(situation)[:500], max_chars=900)
            if acquired.get("items"):
                result["acquired_self"] = acquired
                result["state"] = "recorded"
            elif acquired.get("status") not in {"ok", "empty"}:
                result["acquired_self_status"] = acquired.get("status", "unavailable")
        except (ImportError, OSError, ValueError, TypeError, KeyError):
            result["acquired_self_status"] = "unavailable"
        try:
            from companion_purpose_context import read_purpose_context
            purposes = read_purpose_context(root, scope, limit=3, max_chars=1000)
            if purposes.get("items"):
                result["purposes"] = purposes
                result["state"] = "recorded"
            elif purposes.get("status") == "unavailable":
                result["purposes_status"] = "unavailable"
        except (ImportError, OSError, ValueError, TypeError, KeyError):
            result["purposes_status"] = "unavailable"
    habits = _public_habits()
    if habits:
        result["expression_habits"] = habits
        result["state"] = "recorded"
    if kind != "private":
        return result
    from companion_persona_core import MASTER_QQ, PROFILE_ROOT

    if conversation_id != MASTER_QQ or Path(root).absolute() != PROFILE_ROOT:
        return result
    try:
        from companion_exploration import (_project_experiences_root, read_bound_interest,
                                          read_exploration_mood, read_exploration_tendencies)
    except ImportError:
        return result

    try:
        mood = read_exploration_mood(root)
        if isinstance(mood, dict) and mood.get("scope") == "owner_private" and mood.get("state") == "recorded":
            current = mood["current"]
            result["mood"] = {"text": current["mood_self_report"], "valid_until": current["valid_until"],
                              "source_id": current["source"]["experience_id"]}
    except (OSError, ValueError, TypeError, KeyError):
        pass
    try:
        interest, _ = read_bound_interest(root)
        if isinstance(interest, dict) and interest.get("scope") == "owner_private" and interest.get("status") == "active":
            result["interest"] = {"text": interest["interest"], "revision": interest["revision"],
                                  "source_id": interest["source"]["experience_id"]}
    except (OSError, ValueError, TypeError, KeyError):
        pass
    try:
        tendencies = read_exploration_tendencies(_project_experiences_root())
        for row in reversed(tendencies):
            if row.get("status") not in ("tentatively_stable", "contested") or not row.get("revision_history"):
                continue
            result["tendencies"].append({"text": row["proposition"], "status": row["status"],
                "revision": row["revision"], "source_id": row["revision_history"][-1]["event_id"]})
            if len(result["tendencies"]) == 2:
                break
    except (OSError, ValueError, TypeError, KeyError):
        pass
    if result["mood"] or result["interest"] or result["tendencies"]:
        result["state"] = "recorded"
    return result
