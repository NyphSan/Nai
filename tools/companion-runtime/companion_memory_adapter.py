"""Thin, scope-explicit adapter over the existing companion memory APIs.

This module adds no storage. It preserves the original learning/event IDs and
provenance while presenting a bounded cross-store recall view.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import threading
from pathlib import Path
from typing import Any, Callable


MAX_RECALL_BUDGET_CHARS = 32_000
MIN_RECALL_BUDGET_CHARS = 512
MAX_RECALL_QUERY_CHARS = 240
MAX_AUTHORIZED_SCOPES = 64
MAX_CONTEXT_USAGE_ITEMS = 3
_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_LEARNING = None
_LOAD_LOCK = threading.Lock()


def _learning_module():
    global _LEARNING
    if _LEARNING is not None:
        return _LEARNING
    with _LOAD_LOCK:
        if _LEARNING is not None:
            return _LEARNING
        path = Path(__file__).with_name("companion_learning.py")
        spec = importlib.util.spec_from_file_location("_companion_memory_adapter_learning", path)
        if spec is None or spec.loader is None:
            raise RuntimeError("memory_learning_unavailable")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _LEARNING = module
        return module


def dispatch_memory(root: str | Path, scope: dict[str, Any], operation: str,
                    payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Dispatch through the original API, preserving fields and adding its unified view."""
    if not isinstance(payload, (dict, type(None))):
        return {"status": "refused", "code": "invalid_input"}
    try:
        # Validate the exact original five-field scope here so no adapter caller
        # can use this wrapper to infer, widen, or alias an authorized scope.
        _learning_module()._normalize_scope(scope)
    except Exception:
        return {"status": "refused", "code": "scope_invalid"}
    request_payload = dict(payload or {})
    wants_memory_view = False
    semantic_requested = request_payload.pop("semantic_recall", False)
    if type(semantic_requested) is not bool or semantic_requested and operation != "context":
        return {"status": "refused", "code": "invalid_input"}
    request_id = None
    if "request_id" in request_payload:
        request_id = request_payload.pop("request_id")
        if (operation != "context" or not isinstance(request_id, str)
                or not _REQUEST_ID.fullmatch(request_id)):
            return {"status": "refused", "code": "invalid_input"}
    if operation == "context" and "memory_view" in request_payload:
        flag = request_payload.pop("memory_view")
        if type(flag) is not bool:
            return {"status": "refused", "code": "invalid_input"}
        wants_memory_view = flag
    if request_id is not None and not wants_memory_view:
        return {"status": "refused", "code": "invalid_input"}
    response = _learning_module().dispatch(Path(root), scope, operation, request_payload)
    query = request_payload.get("query") if operation == "context" else None
    if (wants_memory_view and isinstance(query, str) and query.strip()
            and response.get("status") in {"ok", "empty"}):
        semantic_rank = None
        semantic_status = "not_requested"
        if semantic_requested:
            import companion_growth_store as growth
            if growth.SELF_GROWTH_RELEASED:
                from companion_experience_classifier import rank_experiences
                semantic_rank = rank_experiences
                semantic_status = "available"
            else:
                semantic_status = "not_released"
        # Keep the bounded trusted query candidates intact until retention can
        # break equal-relevance ties. This does not change classifier input; its
        # candidate pool remains bounded by companion_experience_query.
        candidate_view_budget = MAX_RECALL_BUDGET_CHARS
        view = recall_memory(Path(root), [scope], query[:MAX_RECALL_QUERY_CHARS],
                             semantic_rank=semantic_rank, budget_chars=candidate_view_budget)
        if semantic_rank is not None and not view.get("diagnostics", {}).get("errors"):
            for item in view.get("items", []):
                if isinstance(item, dict) and item.get("candidate_id"):
                    item["retrieval"] = "semantic"
                    item["semantic_reason"] = item.get("reason")
        if semantic_rank is not None and view.get("diagnostics", {}).get("errors"):
            # A semantic service failure must preserve usable ordinary recall.
            view = recall_memory(Path(root), [scope], query[:MAX_RECALL_QUERY_CHARS],
                                 budget_chars=candidate_view_budget)
            semantic_status = "unavailable_lexical_fallback"
        view = _attach_usage_view(Path(root), [scope], view, request_id=request_id,
                                  query=query[:MAX_RECALL_QUERY_CHARS], budget_chars=3_000)
        response = {**response, "memory_view": view, "semantic_recall_status": semantic_status}
    return response


def _memory_target(item: dict[str, Any]) -> tuple[str, str] | None:
    kind = item.get("kind")
    if kind == "slang" or item.get("entry_id"):
        entry_id = item.get("entry_id")
        return ("learning_entry", entry_id) if isinstance(entry_id, str) and entry_id else None
    candidate_id = item.get("candidate_id")
    if kind in {"event", "person"} and isinstance(candidate_id, str) and candidate_id:
        return "experience_candidate", candidate_id
    return None


def _attach_usage_view(root: Path, scopes: list[dict[str, Any]], view: dict[str, Any], *,
                       request_id: str | None, query: str, budget_chars: int) -> dict[str, Any]:
    """Attach source-version refs and retention projections, then record only returned items."""
    if not isinstance(view, dict) or not isinstance(view.get("items"), list):
        return view
    import companion_growth_store as growth
    import companion_learning_usage as usage
    import companion_memory_retention as retention

    learning = _learning_module()
    allowed = {learning._normalize_scope(scope)[0]: scope for scope in scopes}
    diagnostics = dict(view.get("diagnostics") or {})
    diagnostics["usage_tracking"] = {"status": "partial_error",
                                      "request_id": request_id, "unique_target_count": 0,
                                      "recorded_count": 0, "record_limit": MAX_CONTEXT_USAGE_ITEMS,
                                      "record_error_count": 0, "errors": []}
    prepared = []
    conn = None
    try:
        conn = growth.open_growth_store(root)
    except Exception as exc:
        diagnostics["usage_tracking"]["errors"].append(type(exc).__name__)
    unique_targets: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for original_index, source_item in enumerate(view["items"]):
        if not isinstance(source_item, dict):
            continue
        item = dict(source_item)
        resolved = None
        target_pair = _memory_target(item)
        refs = item.get("source_refs") if isinstance(item.get("source_refs"), list) else []
        ref_scope_keys = {ref.get("scope_key") for ref in refs if isinstance(ref, dict)
                          and isinstance(ref.get("scope_key"), str)}
        item_scope_key = next(iter(ref_scope_keys)) if len(ref_scope_keys) == 1 else None
        if item_scope_key is None and len(allowed) == 1:
            item_scope_key = next(iter(allowed))
        scope = allowed.get(item_scope_key)
        try:
            if conn is None or target_pair is None or scope is None or len(ref_scope_keys) > 1:
                raise growth.GrowthStoreError("memory_target_scope_unavailable")
            target_kind, target_id = target_pair
            resolved = usage.resolve_target(conn, scope, target_kind, target_id)
            if target_kind == "experience_candidate":
                if (item.get("revision") is not None and item.get("revision") != resolved.get("revision")):
                    raise growth.GrowthStoreError("experience_candidate_revision_mismatch")
                matching_source = any(isinstance(ref, dict)
                    and ref.get("scope_key") == item_scope_key
                    and ref.get("source_hash") == resolved.get("source_hash")
                    and (ref.get("event_id") is None or ref.get("event_id") == resolved.get("event_id"))
                    for ref in refs)
                if not matching_source:
                    raise growth.GrowthStoreError("experience_candidate_source_mismatch")
            typed_ref = {"target_kind": target_kind, "target_id": target_id,
                         "target_version": resolved["target_version"]}
            if request_id is not None:
                typed_ref["request_id"] = request_id
            item["memory_ref"] = typed_ref
            projection = retention.assess_retention(conn, scope, target_kind=target_kind,
                target_id=target_id, target_version=resolved["target_version"])
            item["retention"] = {key: projection[key] for key in (
                "schedule", "reason", "protected", "use_value", "applied_receipt_count", "last_applied_at")}
            target_key = (item_scope_key, target_kind, target_id, resolved["target_version"])
            item["usage_status"] = "not_requested" if request_id is None else "not_selected"
            if target_key not in unique_targets:
                unique_targets[target_key] = {"scope": scope, "target": resolved, "item": item}
            else:
                item["usage_duplicate_of"] = unique_targets[target_key]["item"].get("id")
            lexical_rank = item.get("lexical_rank")
            if isinstance(lexical_rank, (int, float)) and not isinstance(lexical_rank, bool):
                relevance = (3, float(lexical_rank))
            elif item.get("semantic_reason") or item.get("retrieval") == "semantic":
                relevance = (4, -original_index)
            elif target_kind == "learning_entry":
                relevance = (3, float(learning._related(query, item.get("key", ""), item.get("meaning", ""))))
            else:
                text = " ".join(str(item.get(field, "")) for field in ("summary", "meaning", "key"))
                relevance = (3, 1.0 if query.strip().casefold() in text.casefold() else 0.0)
            schedule_weight = {"protected": 2.0, "long_term": 1.5, "active": 1.0,
                               "sleep": 0.25, "historical_only": 0.0}.get(item["retention"]["schedule"], 0.0)
            rank = (relevance[0], relevance[1], int(bool(item["retention"]["protected"])),
                    schedule_weight, float(item["retention"]["use_value"] or 0.0), -original_index)
            prepared.append((item, target_key, rank))
        except Exception as exc:
            item["memory_ref"] = None
            item["retention"] = {"schedule": "unavailable", "reason": type(exc).__name__,
                                 "protected": None, "use_value": None}
            item["usage_status"] = "not_recorded" if request_id is not None else "not_requested"
            diagnostics["usage_tracking"]["errors"].append(type(exc).__name__)
            prepared.append((item, None, (0, 0, 0, 0, 0, -original_index)))

    prepared.sort(key=lambda entry: entry[2], reverse=True)
    diagnostics["usage_tracking"]["unique_target_count"] = len(unique_targets)
    diagnostics["response_chars"] = 9999
    result = {**view, "items": [item for item, _, _ in prepared], "diagnostics": diagnostics}
    # Re-enforce the 3000-char whole-view budget after all metadata has been added.
    while len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) > budget_chars and prepared:
        removed, _target_key, _rank = prepared.pop()
        result["items"] = [item for item, _, _ in prepared]
        diagnostics["omitted_count"] = diagnostics.get("omitted_count", 0) + 1
        if len(diagnostics.get("omitted_ids", [])) < 8:
            diagnostics.setdefault("omitted_ids", []).append(removed.get("id"))
        else:
            diagnostics["omitted_ids_truncated"] = True
        diagnostics["status"] = "budget_limited"
        result["diagnostics"] = diagnostics
    if len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) > budget_chars:
        if conn is not None:
            conn.close()
        return {"items": [], "diagnostics": {"status": "budget_limited", "omitted_count": len(view["items"]),
                                               "usage_tracking": {"status": "budget_limited"}}}

    if request_id is not None and conn is not None:
        selected = []
        final_keys = {key for _item, key, _rank in prepared if key is not None}
        selected_seen = set()
        for _item, target_key, _rank in prepared:
            if (target_key in final_keys and target_key not in selected_seen
                    and len(selected) < MAX_CONTEXT_USAGE_ITEMS):
                selected.append((target_key, unique_targets[target_key]))
                selected_seen.add(target_key)
        selected_keys = {key for key, _ in selected}
        for item, target_key, _rank in prepared:
            if target_key in selected_keys:
                item["usage_status"] = "not_recorded"
        # Reserve the largest status text before recording, so the committed view
        # cannot drop an item after its prompt_assembled row has been written.
        result["items"] = [item for item, _, _ in prepared]
        if len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) > budget_chars:
            while prepared and len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) > budget_chars:
                removed, _target_key, _rank = prepared.pop()
                result["items"] = [item for item, _, _ in prepared]
                diagnostics["omitted_count"] = diagnostics.get("omitted_count", 0) + 1
                if len(diagnostics.get("omitted_ids", [])) < 8:
                    diagnostics.setdefault("omitted_ids", []).append(removed.get("id"))
                else:
                    diagnostics["omitted_ids_truncated"] = True
                diagnostics["status"] = "budget_limited"
        final_keys = {key for _item, key, _rank in prepared if key is not None}
        diagnostics["usage_tracking"]["unique_target_count"] = len(final_keys)
        recorded = 0
        for target_key, data in selected:
            if target_key not in final_keys:
                continue
            try:
                receipt = usage.record_typed_context(conn, data["scope"],
                    target_kind=data["target"]["target_kind"], target_id=data["target"]["target_id"],
                    target_version=data["target"]["target_version"], request_id=request_id,
                    stage="prompt_assembled")
                status = receipt.get("status", "recorded")
                if status == "recorded":
                    recorded += 1
            except Exception as exc:
                status = "not_recorded"
                diagnostics["usage_tracking"]["record_error_count"] += 1
            for item, item_key, _rank in prepared:
                if item_key == target_key:
                    item["usage_status"] = status
        diagnostics["usage_tracking"]["recorded_count"] = recorded
        diagnostics["usage_tracking"]["status"] = "recorded" if not diagnostics["usage_tracking"]["record_error_count"] else "partial_error"
        result["items"] = [item for item, _, _ in prepared]
        result["diagnostics"] = diagnostics
    if conn is not None:
        conn.close()
    if request_id is None:
        diagnostics["usage_tracking"]["status"] = "not_requested"
    elif conn is None:
        diagnostics["usage_tracking"]["status"] = "unavailable"
    diagnostics["response_chars"] = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    result["diagnostics"] = diagnostics
    return result


def _source_refs_from_entry(scope_key: str, entry: dict[str, Any]) -> list[dict[str, Any]]:
    refs = []
    for evidence in entry.get("evidence", []):
        if not isinstance(evidence, dict):
            continue
        source_id, digest = evidence.get("source_id"), evidence.get("digest")
        if isinstance(source_id, str) and source_id and isinstance(digest, str) and digest:
            refs.append({"scope_key": scope_key, "source_id": source_id, "source_hash": digest})
    return refs


def _experience_item(record: dict[str, Any]) -> dict[str, Any]:
    attribution = record.get("attribution")
    source_refs = record.get("source_refs")
    if not isinstance(source_refs, list):
        provenance = record.get("provenance")
        if isinstance(provenance, dict):
            source_refs = [{"scope_key": provenance.get("scope_key"),
                            "event_id": record.get("event_id"),
                            "source_hash": provenance.get("source_hash")}]
        else:
            source_refs = []
    return {
        **record,
        "id": record.get("candidate_id"),
        "kind": "event",
        "source_kind": record.get("kind"),
        "source_refs": source_refs,
        "revision": record.get("revision"),
        "attribution": attribution,
        "retrieval_state": record.get(
            "retrieval", "semantic" if "source_refs" in record else "lexical"
        ),
    }


def _relationship_items(learning, root: Path, scopes: list[dict[str, Any]],
                        records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Expose person views only from the existing verified relationship projection."""
    scope_by_key = {learning._normalize_scope(scope)[0]: scope for scope in scopes}
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for record in records:
        actor_id = record.get("actor_id")
        if not isinstance(actor_id, str) or not actor_id:
            continue
        refs = _experience_item(record).get("source_refs")
        if not isinstance(refs, list):
            continue
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            scope_key = ref.get("scope_key")
            scope = scope_by_key.get(scope_key)
            if scope is None:
                continue
            response = learning.dispatch(root, scope, "context", {"query": " ".join(
                token for token in (record.get("summary", ""),) if isinstance(token, str)
            )[:300], "speaker_id": actor_id})
            relationship = response.get("relationship_context") if isinstance(response, dict) else None
            if not isinstance(relationship, dict):
                continue
            for interaction in relationship.get("interactions", []):
                event_id, source_hash = interaction.get("event_id"), interaction.get("source_hash")
                key = (scope_key, event_id) if isinstance(event_id, str) else None
                if (key is None or key in seen or source_hash != ref.get("source_hash")
                        or event_id != ref.get("event_id")):
                    continue
                seen.add(key)
                result.append({
                    "id": interaction.get("event_id"),
                    "kind": "person",
                    "source_kind": "relationship",
                    "event_id": interaction.get("event_id"),
                    "actor_id": actor_id,
                    "summary": interaction.get("facts", ""),
                    "occurred_at": interaction.get("occurred_at"),
                    "candidate_id": record.get("candidate_id"),
                    "entry_id": None,
                    "revision": interaction.get("revision"),
                    "lexical_rank": record.get("lexical_rank"),
                    "semantic_reason": record.get("semantic_reason"),
                    "retrieval": record.get("retrieval"),
                    "attribution": {"speaker_id": actor_id, "about_actor_id": actor_id,
                                    "statement_kind": "direct"},
                    "source_refs": [{"scope_key": scope_key, "event_id": event_id,
                                     "source_hash": source_hash}],
                    "retrieval_state": "relationship_projection",
                })
    return result


def _entry_item(scope_key: str, entry: dict[str, Any]) -> dict[str, Any]:
    # Existing learning entries have no revision counter or target attribution.
    # Keep those facts explicit instead of inventing either field.
    return {
        **entry,
        "id": entry.get("entry_id"),
        "kind": "slang" if entry.get("kind") == "slang" else "event",
        "source_kind": entry.get("kind"),
        "revision": None,
        "attribution": None,
        "source_refs": _source_refs_from_entry(scope_key, entry),
        "retrieval_state": "lexical",
    }


def _item_identity(item: dict[str, Any]) -> tuple[Any, ...]:
    refs = item.get("source_refs") or []
    first = refs[0] if refs else {}
    identity = item.get("candidate_id") or item.get("entry_id") or item.get("event_id")
    return (item.get("kind"), first.get("scope_key"), identity)


def _rendered_size(item: dict[str, Any]) -> int:
    return len(json.dumps(item, ensure_ascii=False, separators=(",", ":")))


def recall_memory(
    root: str | Path,
    scopes: list[dict[str, Any]],
    query: str,
    semantic_rank: Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
    semantic_expand: Callable[[str], list[str]] | None = None,
    budget_chars: int = 8_000,
) -> dict[str, Any]:
    """Recall scoped facts and experiences as a unified, bounded view.

    Scope membership is supplied by the caller and passed through unchanged.
    Lexical retrieval is default; semantic callbacks can only rank/expand the
    trusted experience pool already returned by the existing query module.
    """
    diagnostics: dict[str, Any] = {
        "status": "ok", "scope_count": 0, "experience_count": 0,
        "entry_count": 0, "returned_count": 0, "omitted_count": 0,
        "omitted_ids": [], "errors": [], "index": None,
    }
    if (not isinstance(scopes, list) or len(scopes) > MAX_AUTHORIZED_SCOPES
            or not scopes):
        diagnostics.update({"status": "refused", "code": "scope_list_invalid"})
        return {"items": [], "diagnostics": diagnostics}
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_RECALL_QUERY_CHARS:
        diagnostics.update({"status": "refused", "code": "query_invalid"})
        return {"items": [], "diagnostics": diagnostics}
    if (isinstance(budget_chars, bool) or not isinstance(budget_chars, int)
            or not MIN_RECALL_BUDGET_CHARS <= budget_chars <= MAX_RECALL_BUDGET_CHARS):
        diagnostics.update({"status": "refused", "code": "budget_invalid"})
        return {"items": [], "diagnostics": diagnostics}

    learning = _learning_module()
    normalized_scopes: list[dict[str, Any]] = []
    scope_keys: list[str] = []
    try:
        for scope in scopes:
            key, _encoded = learning._normalize_scope(scope)
            normalized_scopes.append(dict(scope))
            scope_keys.append(key)
    except Exception:
        diagnostics.update({"status": "refused", "code": "scope_invalid"})
        return {"items": [], "diagnostics": diagnostics}
    diagnostics["scope_count"] = len(normalized_scopes)

    items: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    try:
        experience_result = learning.read_authorized_experiences(
            Path(root), normalized_scopes, query,
            semantic_rank=semantic_rank, semantic_expand=semantic_expand,
            include_index=True,
        )
        experiences = experience_result.get("experiences", [])
        records = experiences
        diagnostics["index"] = experience_result.get("index")
        diagnostics["experience_count"] = len(experiences)
        for record in experiences:
            item = _experience_item(record)
            identity = _item_identity(item)
            if identity not in seen:
                seen.add(identity)
                items.append(item)
    except Exception as exc:
        diagnostics["errors"].append({"source": "experience", "code": type(exc).__name__})

    try:
        for item in _relationship_items(learning, Path(root), normalized_scopes, records):
            identity = _item_identity(item)
            if identity not in seen:
                seen.add(identity)
                items.append(item)
    except Exception as exc:
        diagnostics["errors"].append({"source": "relationship", "code": type(exc).__name__})

    for scope, scope_key in zip(normalized_scopes, scope_keys):
        response = learning.dispatch(Path(root), scope, "context", {"query": query[:300]})
        if response.get("status") not in {"ok", "empty"}:
            diagnostics["errors"].append({"source": "learning_entry", "scope_key": scope_key,
                                          "code": response.get("code", response.get("status", "read_failed"))})
            continue
        entries = response.get("entries", [])
        diagnostics["entry_count"] += len(entries)
        for entry in entries:
            item = _entry_item(scope_key, entry)
            identity = _item_identity(item)
            if identity not in seen:
                seen.add(identity)
                items.append(item)

    returned: list[dict[str, Any]] = []
    used_chars = 0
    # Leave a bounded diagnostics reserve without cutting the candidate pool in
    # half. At the default 3000-char public view this stays at 2400 item chars;
    # the adapter may use its 32k candidate budget before final public trimming.
    reserve = min(2_000, max(600, budget_chars // 16))
    item_budget = max(0, budget_chars - reserve)
    for item in items:
        cost = _rendered_size(item)
        if used_chars + cost <= item_budget:
            returned.append(item)
            used_chars += cost
        else:
            diagnostics["omitted_count"] += 1
            if len(diagnostics["omitted_ids"]) < 8:
                diagnostics["omitted_ids"].append(item.get("id"))
            else:
                diagnostics["omitted_ids_truncated"] = True
    if diagnostics["errors"]:
        diagnostics["status"] = "partial_error"
    elif diagnostics["omitted_count"]:
        diagnostics["status"] = "budget_limited"
    elif not returned:
        diagnostics["status"] = "no_match_in_authorized_scopes"
    diagnostics["returned_count"] = len(returned)
    diagnostics["used_chars"] = used_chars
    result = {"items": returned, "diagnostics": diagnostics}
    while len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) > budget_chars and returned:
        removed = returned.pop()
        used_chars -= _rendered_size(removed)
        diagnostics["returned_count"] = len(returned)
        diagnostics["used_chars"] = used_chars
        diagnostics["omitted_count"] += 1
        if len(diagnostics["omitted_ids"]) < 8:
            diagnostics["omitted_ids"].append(removed.get("id"))
        else:
            diagnostics["omitted_ids_truncated"] = True
        diagnostics["status"] = "budget_limited"
    if len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) > budget_chars:
        # Diagnostics are bounded by the caller-supplied scope count, but an
        # unusually tiny direct budget still gets a concise truthful receipt.
        diagnostics = {"status": diagnostics["status"], "omitted_count": diagnostics["omitted_count"],
                       "reason": "budget_limited"}
        result = {"items": returned, "diagnostics": diagnostics}
    diagnostics["response_chars"] = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    if len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) > budget_chars:
        # The minimum budget keeps even this final size field inside the limit.
        diagnostics.pop("response_chars", None)
    return result


def main() -> int:
    """Read/write one JSON request using companion_learning.py's CLI contract."""
    try:
        request = json.load(sys.stdin)
        result = dispatch_memory(Path(request["root"]), request["scope"], request["operation"],
                                 request.get("payload", {}))
    except Exception:
        result = {"status": "refused", "code": "invalid_request"}
    sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
