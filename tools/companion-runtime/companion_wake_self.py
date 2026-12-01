"""Read-only, owner-bound self state for one primary-persona wake."""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any


SCHEMA = "nai-wake-self-v1"
MAX_EXPERIENCES = 3
MAX_QUESTIONS = 3
MAX_AGENDA_ITEMS = 3
_RESULT_FIELDS = {
    "status", "reason", "source", "source_sha256", "question_id", "question_revision",
    "question_progress", "question_finding", "remaining_unknown", "discovery_status",
    "recovered_persisted_result", "error_category", "error_phase", "next_source",
}


class WakeSelfUnavailable(RuntimeError):
    pass


def _scope_key(scope: dict[str, Any]) -> tuple[str, dict[str, str]]:
    try:
        runtime = Path(__file__).resolve(strict=True).parent
        if str(runtime) not in sys.path:
            sys.path.insert(0, str(runtime))
        from companion_growth_store import normalize_scope
        key, encoded = normalize_scope(scope)
        normalized = json.loads(encoded)
    except Exception as exc:
        raise WakeSelfUnavailable("scope_invalid") from exc
    if normalized.get("personaId") != "wakaba_mutsumi" or normalized.get("kind") != "private":
        raise WakeSelfUnavailable("owner_private_scope_required")
    return key, normalized


def _canonical_owner_binding(profile_root: str | Path, scope: dict[str, Any]) -> tuple[Path, dict[str, str]]:
    """Prove the request is the currently configured primary owner private route."""
    try:
        runtime = Path(__file__).resolve(strict=True).parent
        plugin = runtime.parent.parent / "plugins" / "gptniang-core"
        if str(runtime) not in sys.path:
            sys.path.insert(0, str(runtime))
        if str(plugin) not in sys.path:
            sys.path.insert(0, str(plugin))
        import companion_persona_core as core
        import admin_config
        expected_core = (runtime / "companion_persona_core.py").resolve(strict=True)
        expected_admin = (plugin / "admin_config.py").resolve(strict=True)
        if (Path(core.__file__).resolve(strict=True) != expected_core
                or Path(admin_config.__file__).resolve(strict=True) != expected_admin):
            raise WakeSelfUnavailable("persona_core_mismatch")
        canonical_profile = Path(core.PROFILE_ROOT).resolve(strict=True)
        provided_root = Path(profile_root).resolve(strict=True)
        if provided_root != canonical_profile:
            raise WakeSelfUnavailable("profile_unbound")
        scopes = admin_config.available_scopes(Path(core.PROJECT_ROOT), canonical_profile)
        owner = scopes.get("owner")
        if not isinstance(owner, dict):
            raise WakeSelfUnavailable("owner_binding_unavailable")
        root = Path(owner.get("root")).resolve(strict=True)
        if root != canonical_profile:
            raise WakeSelfUnavailable("owner_root_mismatch")
        bound_scope = {"personaId": core.PERSONA_ID, "sessionId": owner.get("session"),
                       "kind": "private", "conversationId": owner.get("peer"), "botId": owner.get("bot")}
        _key, normalized_bound = _scope_key(bound_scope)
        _key, normalized_requested = _scope_key(scope)
        if normalized_requested != normalized_bound:
            raise WakeSelfUnavailable("owner_scope_mismatch")
        return root, normalized_bound
    except WakeSelfUnavailable:
        raise
    except Exception as exc:
        raise WakeSelfUnavailable("owner_binding_unavailable") from exc


def _status(value: Any, *, has_items: bool) -> str:
    if not isinstance(value, dict):
        return "unavailable"
    status = value.get("status")
    if status in {"ok", "active", "ready"}:
        return "ok" if has_items else "empty"
    if status in {"empty", "none", "inactive"}:
        return "empty"
    if status in {"partial", "unavailable", "failed", "invalid", "denied"}:
        return status
    return "unavailable"


def _interest(root: Path) -> dict[str, Any]:
    try:
        from companion_exploration import read_bound_interest
        state, _record = read_bound_interest(root)
        if state is None:
            return {"status": "empty", "items": []}
        source = state.get("source") if isinstance(state, dict) else None
        interest = state.get("interest") if isinstance(state, dict) else None
        revision = state.get("revision") if isinstance(state, dict) else None
        experience_id = source.get("experience_id") if isinstance(source, dict) else None
        source_hash = source.get("source_sha256") if isinstance(source, dict) else None
        if (state.get("status") not in {"active", "retired"}
                or not isinstance(interest, str) or not interest.strip() or type(revision) is not int
                or revision < 1 or not isinstance(experience_id, str) or not experience_id
                or not isinstance(source_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", source_hash)):
            return {"status": "unavailable", "items": [], "error": "interest_projection_invalid"}
        if state["status"] == "retired":
            return {"status": "empty", "state": "retired", "revision": revision,
                    "source_id": experience_id, "source_hash": source_hash, "items": []}
        return {"status": "ok", "items": [{"source_id": experience_id, "source_hash": source_hash,
                "revision": revision, "text": interest[:500]}]}
    except Exception as exc:
        return {"status": "unavailable", "items": [], "error": "interest_read_failed",
                "error_type": type(exc).__name__}


def _experiences(scope: dict[str, str]) -> dict[str, Any]:
    try:
        plugin = Path(__file__).resolve().parents[2] / "plugins" / "gptniang-core"
        if str(plugin) not in sys.path:
            sys.path.insert(0, str(plugin))
        import persona_experiences
        from companion_own_questions import resolve_exploration_ref
        value = persona_experiences.list_owner_experiences(authorize_owner=lambda: True,
                                                            page_size=MAX_EXPERIENCES)
        if not isinstance(value, dict) or not isinstance(value.get("items"), list):
            return {"status": "unavailable", "items": [], "error": "experience_response_invalid"}
        items = []
        invalid = False
        for row in value["items"][:MAX_EXPERIENCES]:
            if not isinstance(row, dict) or row.get("verification") != "verified" or not isinstance(row.get("id"), str):
                invalid = True
                continue
            ref = resolve_exploration_ref(Path(__file__).resolve().parents[2] / "outputs" / "2026-10-27-gpt-companion-roadmap" / "runtime-data",
                                          scope, row["id"])
            if not isinstance(ref, dict) or ref.get("event_id") != row["id"]:
                invalid = True
                continue
            item = {"source_id": row["id"], "source_hash": ref["source_hash"],
                    "occurred_at": row.get("occurred_at"),
                    "source_fact_excerpt": row.get("source_fact_excerpt", "")[:500],
                    "feeling_at_time": row.get("feeling_at_time", "")[:300],
                    "follow_up_interest": row.get("follow_up_interest", "")[:400],
                    "sources": row.get("sources", [])[:4]}
            items.append(item)
        status = value.get("status")
        if value.get("errors") or (value.get("coverage") or {}).get("partial"):
            return {"status": "partial", "items": items,
                    "error": "experience_coverage_partial"}
        if invalid:
            return {"status": "partial", "items": items, "error": "experience_items_unverifiable"}
        return {"status": "ok" if items else "empty", "items": items}
    except Exception as exc:
        return {"status": "unavailable", "items": [], "error": "experience_read_failed",
                "error_type": type(exc).__name__}


def _questions(root: Path, scope: dict[str, str]) -> dict[str, Any]:
    try:
        from companion_own_questions import list_questions
        value = list_questions(root, scope, limit=100)
        if not isinstance(value, dict) or not isinstance(value.get("items"), list):
            return {"status": "unavailable", "items": [], "error": "question_response_invalid"}
        items = []
        for row in value["items"]:
            if not isinstance(row, dict) or row.get("state") not in {"open", "partial"}:
                continue
            item = {key: row.get(key) for key in (
                "question_id", "revision", "state", "first_occurred_at", "registered_at",
                "last_progress_at", "updated_at") if key in row}
            for key, limit in (("question", 300), ("why_care", 240), ("unknown", 500)):
                if isinstance(row.get(key), str):
                    item[key] = row[key][:limit]
            sources = []
            for source in row.get("sources", [])[:3] if isinstance(row.get("sources"), list) else []:
                if isinstance(source, dict):
                    sources.append({key: source[key][:500] if isinstance(source.get(key), str) else source.get(key)
                                    for key in ("event_id", "source_hash", "occurred_at", "kind", "evidence_role",
                                                "evidence_origin", "proof_ref", "url", "result_hash", "day",
                                                "attempt_no", "outcome") if key in source})
            materials = []
            for material in row.get("materials", [])[:3] if isinstance(row.get("materials"), list) else []:
                if isinstance(material, dict):
                    materials.append({key: material[key][:600] if isinstance(material.get(key), str) else material.get(key)
                                      for key in ("url", "sha256", "agenda_id", "daily_attempt_id", "occurred_at",
                                                  "remaining_unknown") if key in material})
            findings = []
            for finding in row.get("findings", [])[:3] if isinstance(row.get("findings"), list) else []:
                if isinstance(finding, dict):
                    findings.append({key: finding[key][:400] if isinstance(finding.get(key), str) else finding.get(key)
                                     for key in ("text", "basis", "unresolved", "agenda_id", "result_status",
                                                 "source_hash") if key in finding})
            item["sources"], item["materials"], item["findings"] = sources, materials, findings
            item["agenda_ids"] = row.get("agenda_ids", [])[:3] if isinstance(row.get("agenda_ids"), list) else []
            revisits = []
            for revisit in row.get("revisits", [])[:3] if isinstance(row.get("revisits"), list) else []:
                if not isinstance(revisit, dict):
                    continue
                revisits.append({key: revisit[key][:300] if isinstance(revisit.get(key), str) else revisit.get(key)
                                 for key in ("outcome", "recorded_at", "reason", "next_angle", "waiting_for")
                                 if key in revisit})
            item["revisits"] = revisits
            items.append(item)
            if len(items) >= MAX_QUESTIONS:
                break
        status = value.get("status")
        if status == "unavailable":
            return {"status": "unavailable", "items": items,
                    "error": value.get("error", "question_read_failed")}
        if status == "partial":
            return {"status": "partial", "items": items, "error": "question_projection_partial"}
        return {"status": "ok" if items else "empty", "items": items}
    except Exception as exc:
        return {"status": "unavailable", "items": [], "error": "question_read_failed",
                "error_type": type(exc).__name__}


def _acquired_self(root: Path, scope: dict[str, str], situation: str) -> dict[str, Any]:
    try:
        from companion_persona_self import read_persona_self
        value = read_persona_self(root, scope, situation, max_chars=900, limit=3)
        if not isinstance(value, dict) or not isinstance(value.get("items"), list):
            return {"status": "unavailable", "items": [], "error": "self_response_invalid"}
        status = _status(value, has_items=bool(value["items"]))
        return {"status": status, "revision": value.get("revision"),
                "items": value["items"][:3], "diagnostics": value.get("diagnostics", {})}
    except Exception as exc:
        return {"status": "unavailable", "items": [], "error": "self_read_failed",
                "error_type": type(exc).__name__}


def _safe_previous_result(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    output = {}
    for key in _RESULT_FIELDS:
        value = raw.get(key)
        if key == "next_source" and isinstance(value, dict):
            next_source = {name: value[name] for name in ("question", "source", "url")
                           if isinstance(value.get(name), str)}
            if next_source:
                output[key] = next_source
        elif key == "question_progress" and isinstance(value, dict):
            progress = {name: value[name][:500] if isinstance(value.get(name), str) else value.get(name)
                        for name in ("status", "state", "question_id", "revision", "remaining_unknown",
                                     "finding", "waiting_for") if name in value}
            if progress:
                output[key] = progress
        elif isinstance(value, str) and len(value) <= 2048:
            output[key] = value
        elif key == "recovered_persisted_result" and value is True:
            output[key] = True
    return output or None


def _previous_action(root: Path, scope: dict[str, str]) -> dict[str, Any]:
    try:
        import companion_learning_agenda as agenda
        value = agenda.read_agenda(root, scope, limit=100)
        if not isinstance(value, dict) or not isinstance(value.get("items"), list):
            return {"status": "unavailable", "item": None, "error": "agenda_response_invalid"}
        if value.get("status") == "unavailable":
            return {"status": "unavailable", "item": None, "error": "agenda_read_unavailable"}
        completed = [row for row in value["items"] if isinstance(row, dict)
                     and row.get("status") in {"learned", "no_learning", "failed", "source_unreadable", "superseded"}]
        completed.sort(key=lambda row: str(row.get("updated_at") or ""), reverse=True)
        if not completed:
            status = "partial" if value.get("status") == "unavailable" else "empty"
            return {"status": status, "item": None}
        row = completed[0]
        return {"status": "ok", "item": {
            key: row.get(key) for key in ("agenda_id", "source_id", "source_hash", "source_revision",
                "action_kind", "status", "updated_at", "question_id", "question_revision",
                "attempt_count", "last_progress_at") if key in row},
            "last_result": _safe_previous_result(row.get("last_result"))}
    except Exception as exc:
        return {"status": "unavailable", "item": None, "error": "agenda_read_failed",
                "error_type": type(exc).__name__}


def read_wake_self(profile_root: str | Path, scope: dict[str, Any], situation: str = "owner wake") -> dict[str, Any]:
    """Read existing owner-persona state, exact owner questions, and recent work."""
    try:
        _scope_key(scope)
    except WakeSelfUnavailable as exc:
        return {"schema": SCHEMA, "status": "refused", "error": str(exc)}
    try:
        root, bound_scope = _canonical_owner_binding(profile_root, scope)
    except WakeSelfUnavailable as exc:
        return {"schema": SCHEMA, "status": "refused", "error": str(exc)}
    if not isinstance(situation, str) or len(situation) > 500:
        return {"schema": SCHEMA, "status": "refused", "error": "situation_invalid"}
    parts = {
        "interest": _interest(root),
        "acquired_self": _acquired_self(root, bound_scope, situation),
        "experiences": _experiences(bound_scope),
        "questions": _questions(root, bound_scope),
        "previous_action": _previous_action(root, bound_scope),
    }
    statuses = [value["status"] for value in parts.values()]
    status = "ok" if all(item in {"ok", "empty"} for item in statuses) else "partial"
    if all(item == "empty" for item in statuses):
        status = "empty"
    return {"schema": SCHEMA, "status": status, "scope": bound_scope, **parts}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if len(args) != 3:
            raise ValueError("arguments_invalid")
        value = json.loads(args[1])
        if not isinstance(value, dict):
            raise ValueError("scope_invalid")
        result = read_wake_self(args[0], value, args[2])
    except Exception:
        result = {"schema": SCHEMA, "status": "unavailable", "error": "wake_self_read_failed"}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
