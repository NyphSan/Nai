"""Bound acquired-self writeback for one verified public-reading reflection.

The caller owns the daily/agenda result lifecycle. This adapter binds validated
reflection output to one deterministic, same-scope experience event, then reuses
the canonical growth bridge for revision, role-card, visibility, and release-gate
checks. It never invokes a model or reads the network.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
from typing import Any


MAX_FACTS = 1_200
MAX_CHANGES = 2
SOURCE_REF = "R1"


def checkpoint_hash(value: dict[str, Any]) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _growth_profile_enabled(root: Path) -> bool:
    """Mirror companion_growth_episodes.growthConfig without changing profile ownership."""
    parent = root.parent
    profile = parent.parent if parent.name in {"private-routes", "group-routes"} else root
    config_path = profile / "growth.json"
    try:
        if config_path.is_symlink() or not config_path.is_file():
            return False
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(config, dict) and config.get("enabled") is True


def make_reflection_checkpoint(*, attempt_id: str, source: str, source_sha256: str,
                               requested_url: str, question: str, item_question: str, seed_source: str,
                               question_id: str | None, question_revision: int | None,
                               action_kind: str, occurred_at: str, role_card_sha256: str | None,
                               reflection: dict[str, Any], self_context: list[dict[str, Any]] | None = None,
                               material: dict[str, Any] | None = None) -> dict[str, Any]:
    if (not isinstance(attempt_id, str) or not attempt_id or len(attempt_id) > 200
            or not isinstance(source, str) or not source.startswith("https://")
            or not isinstance(requested_url, str) or not requested_url.startswith("https://")
            or not isinstance(source_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", source_sha256)
            or not isinstance(question, str) or not question.strip() or len(question) > 300
            or not isinstance(item_question, str) or not item_question.strip() or len(item_question) > 300
            or not isinstance(seed_source, str) or not seed_source or len(seed_source) > 256
            or question_id is not None and (not isinstance(question_id, str) or not question_id or len(question_id) > 128)
            or question_revision is not None and (type(question_revision) is not int or question_revision < 1)
            or action_kind not in {"public_read", "link_discovery"}
            or role_card_sha256 is not None and not re.fullmatch(r"[a-f0-9]{64}", role_card_sha256)
            or not isinstance(reflection, dict)
            or self_context is not None and (not isinstance(self_context, list) or len(self_context) > 3)):
        raise ValueError("reading_reflection_checkpoint_invalid")
    datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
    if not isinstance(material, dict) or set(material) != {"title", "content", "links", "reader_truncated",
            "content_truncated", "content_chars_total", "content_chars_provided", "prompt"}:
        raise ValueError("reading_reflection_material_invalid")
    content = material.get("content")
    prompt = material.get("prompt")
    if (not isinstance(content, str) or len(content) > 12_000
            or hashlib.sha256(content.encode("utf-8")).hexdigest() != source_sha256
            or not isinstance(material.get("title"), str) or len(material["title"]) > 200
            or not isinstance(material.get("links"), list) or len(material["links"]) > 20
            or any(not isinstance(link, str) or len(link) > 180 for link in material["links"])
            or material.get("reader_truncated") not in {None, True, False}
            or type(material.get("content_truncated")) is not bool
            or type(material.get("content_chars_total")) is not int
            or type(material.get("content_chars_provided")) is not int
            or not isinstance(prompt, dict) or prompt.get("source") != source
            or prompt.get("question") != question or prompt.get("seed_source") != seed_source
            or prompt.get("content") != content[:5_000]):
        raise ValueError("reading_reflection_material_invalid")
    value = {"version": 1, "attempt_id": attempt_id, "source": source,
             "requested_url": requested_url, "question": question, "item_question": item_question,
             "seed_source": seed_source,
             "question_id": question_id, "question_revision": question_revision,
             "source_sha256": source_sha256, "action_kind": action_kind,
             "occurred_at": occurred_at, "role_card_sha256": role_card_sha256,
             "reflection": reflection, "self_context": self_context or [], "material": material}
    if len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) > 65_536:
        raise ValueError("reading_reflection_checkpoint_too_large")
    return value


def validate_reflection_checkpoint(value: Any, *, attempt_id: str, requested_url: str,
                                   question: str, item_question: str, seed_source: str, question_id: str | None,
                                   question_revision: int | None, action_kind: str) -> dict[str, Any] | None:
    expected = {"version", "attempt_id", "source", "requested_url", "question", "item_question", "seed_source",
                "question_id", "question_revision", "source_sha256", "action_kind", "occurred_at",
                "role_card_sha256", "reflection", "self_context", "material"}
    if (not isinstance(value, dict) or set(value) != expected or value.get("version") != 1
            or value.get("attempt_id") != attempt_id or value.get("requested_url") != requested_url
            or value.get("question") != question or value.get("seed_source") != seed_source
            or value.get("item_question") != item_question
            or value.get("question_id") != question_id or value.get("question_revision") != question_revision
            or value.get("action_kind") != action_kind
            or not isinstance(value.get("reflection"), dict)):
        return None
    try:
        return make_reflection_checkpoint(**{key: value[key] for key in expected if key != "version"})
    except (TypeError, ValueError):
        return None


def _scope_parts(scope: dict[str, Any]) -> tuple[str, str]:
    if (not isinstance(scope, dict) or scope.get("kind") not in {"private", "group", "self"}
            or not isinstance(scope.get("conversationId"), str) or not scope["conversationId"]):
        raise ValueError("reading_self_scope_invalid")
    return scope["kind"], scope["conversationId"]


def _role_card_hash(prompt: dict[str, Any]) -> str | None:
    brain = prompt.get("brain_context")
    evidence = brain.get("evidence") if isinstance(brain, dict) else None
    if not isinstance(evidence, list):
        return None
    hashes = {item.get("source_id", "")[len("character:"):]
              for item in evidence if isinstance(item, dict)
              and isinstance(item.get("source_id"), str)
              and item["source_id"].startswith("character:")}
    if len(hashes) != 1:
        return None
    value = next(iter(hashes))
    return value if re.fullmatch(r"[a-f0-9]{64}", value) else None


def _validated_changes(reflection: dict[str, Any], *, content: str,
                       self_context: list[dict[str, Any]]) -> list[dict[str, Any]]:
    raw = reflection.get("self_changes", [])
    if not isinstance(raw, list) or len(raw) > MAX_CHANGES:
        raise ValueError("self_changes_invalid")
    if not raw:
        return []
    # Reuse the canonical reflection validator. The trusted reader has already
    # authenticated this body; setting the excerpt to that exact body lets the
    # validator check quoted evidence without changing its source semantics.
    import companion_growth_reflection as growth_reflection
    request = {"self_context": self_context}
    source = {"ref": SOURCE_REF, "excerpt": content}
    prompt_refs = {SOURCE_REF: source}
    checked = [growth_reflection._validate_self_change(item, request, prompt_refs) for item in raw]
    if len({(item["state_id"], item["dimension"]) for item in checked}) != len(checked):
        raise ValueError("self_changes_duplicate_target")
    return checked


def _facts(url: str, body_sha256: str, changes: list[dict[str, Any]]) -> str:
    quotes = list(dict.fromkeys(item["quote"] for change in changes for item in change["evidence"]))
    rows = ["奈的公开阅读反思", f"公开来源：{url}", f"正文SHA-256：{body_sha256}"]
    rows.extend(f"原文摘录：{quote}" for quote in quotes)
    facts = "\n".join(rows)
    if len(facts) > MAX_FACTS:
        raise ValueError("reading_self_event_too_large")
    return facts


def _event(scope: dict[str, Any], *, attempt_id: str, url: str, body_sha256: str,
           changes: list[dict[str, Any]], occurred_at: str) -> dict[str, Any]:
    if (not isinstance(url, str) or not url.startswith("https://")
            or not re.fullmatch(r"[a-f0-9]{64}", body_sha256)
            or not isinstance(attempt_id, str) or not attempt_id or len(attempt_id) > 200):
        raise ValueError("reading_self_source_invalid")
    datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
    kind, conversation = _scope_parts(scope)
    scope_key = hashlib.sha256(f"{kind}\0{conversation}".encode("utf-8")).hexdigest()
    event_id = "reading-self:" + hashlib.sha256(
        f"{scope_key}\0{attempt_id}\0{body_sha256}".encode("utf-8")).hexdigest()
    facts = _facts(url, body_sha256, changes)
    event_hash = hashlib.sha256(facts.encode("utf-8")).hexdigest()
    return {"event_id": event_id, "source_hash": event_hash, "occurred_at": occurred_at,
            "actor_id": "nai", "event_kind": "exploration", "facts": facts,
            "outcome": "self_reflection", "url": url, "body_sha256": body_sha256,
            "settlement_reason": "reading_self_source"}


def _persist_source_event(root: str, scope: dict[str, Any], event: dict[str, Any]) -> bool:
    """Record an evidence event without enqueueing it for topic organization."""
    import companion_learning as learning
    import companion_memory_catalog as catalog
    scope_key, scope_json = learning._normalize_scope(scope)
    database = catalog._database_path(root, create=False)
    conn = catalog._connect_readwrite(database)
    try:
        learning._validate_catalog_scope(conn, scope_json)
        encoded = json.dumps({key: event[key] for key in (
            "event_id", "source_hash", "occurred_at", "actor_id", "event_kind", "facts", "outcome")},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        payload_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        conn.execute("BEGIN IMMEDIATE")
        prior = conn.execute("SELECT payload_hash,event_json,state,settle_hash,candidate_id FROM experience_events "
                             "WHERE scope_key=? AND event_id=?", (scope_key, event["event_id"])).fetchone()
        if prior:
            if prior[0] != payload_hash or prior[2] != "settled" or prior[3] != event["settlement_reason"] or prior[4] is not None:
                conn.execute("ROLLBACK")
                code = ("payload" if prior[0] != payload_hash else "state" if prior[2] != "settled"
                        else "settlement" if prior[3] != event["settlement_reason"] else "candidate")
                raise ValueError(f"reading_self_source_conflict_{code}")
            conn.execute("COMMIT")
            return True
        conn.execute("INSERT INTO experience_events(scope_key,event_id,source_hash,payload_hash,event_json,state,"
                     "settle_hash,candidate_id,created_at,settled_at) VALUES(?,?,?,?,?,'settled',?,NULL,?,?)",
                     (scope_key, event["event_id"], event["source_hash"], payload_hash, encoded,
                      event["settlement_reason"], event["occurred_at"], event["occurred_at"]))
        conn.execute("COMMIT")
        return False
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def persist_reading_self(root: str, scope: dict[str, Any], prompt: dict[str, Any],
                         reflection: dict[str, Any], *, attempt_id: str,
                         occurred_at: str, action_kind: str,
                         trusted_role_card_sha256: str | None = None,
                         trusted_source_sha256: str | None = None) -> dict[str, Any]:
    """Persist only self changes grounded in the current, verified public body.

    A result object is always returned so a rejected/disabled self branch does
    not fail ordinary reading or topic learning.
    """
    if action_kind != "public_read":
        return {"status": "not_applicable", "proposal": [], "receipts": []}
    root = Path(root).resolve(strict=True)
    content = prompt.get("content") if isinstance(prompt, dict) else None
    url = prompt.get("source") if isinstance(prompt, dict) else None
    if not isinstance(content, str) or not content.strip() or not isinstance(url, str):
        return {"status": "source_unavailable", "proposal": [], "receipts": []}
    raw = reflection.get("self_changes", []) if isinstance(reflection, dict) else []
    if not isinstance(raw, list) or not raw:
        return {"status": "no_change", "proposal": [], "receipts": []}
    try:
        import companion_growth_store as growth
        if not growth.SELF_GROWTH_RELEASED:
            return {"status": "unavailable", "reason": "release_closed", "proposal": [], "receipts": []}
        if not _growth_profile_enabled(root):
            return {"status": "disabled", "reason": "growth_profile_disabled", "proposal": [], "receipts": []}
        role_hash = trusted_role_card_sha256 or _role_card_hash(prompt)
        if role_hash is None:
            return {"status": "unavailable", "reason": "role_card_unavailable", "proposal": [], "receipts": []}
        trusted = prompt.get("personal_state")
        state = trusted.get("acquired_self") if isinstance(trusted, dict) else None
        self_context = state.get("items", []) if isinstance(state, dict) else []
        if not isinstance(self_context, list) or len(self_context) > 3:
            return {"status": "unavailable", "reason": "self_context_unavailable", "proposal": [], "receipts": []}
        changes = _validated_changes(reflection, content=content, self_context=self_context)
        if not changes:
            return {"status": "no_change", "proposal": [], "receipts": []}
        body_sha256 = trusted_source_sha256 or hashlib.sha256(content.encode("utf-8")).hexdigest()
        if not re.fullmatch(r"[a-f0-9]{64}", body_sha256):
            return {"status": "source_unavailable", "reason": "source_hash_unavailable",
                    "proposal": [], "receipts": []}
        event = _event(scope, attempt_id=attempt_id, url=url, body_sha256=body_sha256,
                       changes=changes, occurred_at=occurred_at)
        _persist_source_event(root, scope, event)
        kind, conversation = _scope_parts(scope)
        # The bridge owns the actual source verification and visibility checks.
        changes_for_bridge = []
        for change in changes:
            changes_for_bridge.append({**change, "evidence": [
                {"ref": event["event_id"], "quote": item["quote"]} for item in change["evidence"]]})
        proposal = {"status": "ok", "episode_id": event["event_id"],
                    "actor": {"id": "nai"}, "scope": {"kind": kind, "id": conversation},
                    "candidates": [], "questions": [], "self_changes": changes_for_bridge,
                    "role_card_sha256": role_hash, "self_context": self_context}
        source = {"event_id": event["event_id"], "source_hash": event["source_hash"],
                  "actor_id": event["actor_id"], "occurred_at": event["occurred_at"],
                  "event_kind": event["event_kind"], "outcome": event["outcome"],
                  "facts": event["facts"], "sourcePlugin": "companion-daily-reading-self@1.0.0"}
        import companion_growth_bridge as bridge
        result = bridge.dispatch(root, scope, "propose", {"episodeId": event["event_id"], "kind": "tool_result",
            "actor": "nai", "proposal": proposal, "sources": [source]})
        receipts = result.get("self_changes", []) if isinstance(result, dict) else []
        status = result.get("status") if isinstance(result, dict) else None
        persisted = (status == "ok" and isinstance(receipts, list) and len(receipts) == len(changes)
            and all(isinstance(item, dict) and item.get("status") in {"created", "updated", "duplicate"}
                    for item in receipts))
        return {"status": "persisted" if persisted else "unavailable",
                **({"reason": result.get("error_code", "self_receipt_unavailable")}
                   if not persisted else {}),
                "event_id": event["event_id"], "event_hash": event["source_hash"],
                "source": url, "source_sha256": body_sha256, "role_card_sha256": role_hash,
                "settlement_reason": event["settlement_reason"],
                "proposal": changes, "receipts": receipts}
    except Exception as exc:
        return {"status": "unavailable", "reason": str(exc)[:80], "proposal": [], "receipts": []}


def validate_result(value: Any) -> dict[str, Any]:
    """Validate bounded durable result fields before daily/agenda persistence."""
    allowed = {"status", "reason", "event_id", "event_hash", "source", "source_sha256",
               "role_card_sha256", "settlement_reason", "proposal", "receipts"}
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError("reading_self_result_invalid")
    status = value.get("status")
    if status not in {"not_applicable", "source_unavailable", "no_change", "unavailable", "disabled", "persisted"}:
        raise ValueError("reading_self_result_invalid")
    for key in ("event_hash", "source_sha256", "role_card_sha256"):
        item = value.get(key)
        if item is not None and (not isinstance(item, str) or not re.fullmatch(r"[a-f0-9]{64}", item)):
            raise ValueError("reading_self_result_invalid")
    if value.get("event_id") is not None and (not isinstance(value["event_id"], str) or len(value["event_id"]) > 120):
        raise ValueError("reading_self_result_invalid")
    if value.get("source") is not None and (not isinstance(value["source"], str) or len(value["source"]) > 180):
        raise ValueError("reading_self_result_invalid")
    if value.get("settlement_reason") not in {None, "reading_self_source"}:
        raise ValueError("reading_self_result_invalid")
    proposal, receipts = value.get("proposal", []), value.get("receipts", [])
    if not isinstance(proposal, list) or len(proposal) > MAX_CHANGES or not isinstance(receipts, list) or len(receipts) > MAX_CHANGES:
        raise ValueError("reading_self_result_invalid")
    encoded = json.dumps({"proposal": proposal, "receipts": receipts}, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) > 6000:
        raise ValueError("reading_self_result_invalid")
    for change in proposal:
        if (not isinstance(change, dict) or set(change) != {"dimension", "statement", "previous_understanding",
                "applicability", "counterevidence", "visibility", "stability", "state_id", "expected_revision", "evidence"}
                or not isinstance(change.get("statement"), str) or len(change["statement"]) > 240
                or not isinstance(change.get("evidence"), list) or not 1 <= len(change["evidence"]) <= 6):
            raise ValueError("reading_self_result_invalid")
    for receipt in receipts:
        if (not isinstance(receipt, dict) or receipt.get("status") not in {
                "created", "updated", "duplicate", "unavailable"}):
            raise ValueError("reading_self_result_invalid")
    return {key: value[key] for key in allowed if key in value}
