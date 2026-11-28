"""Thin, scope-explicit adapter over the existing companion memory APIs.

This module adds no storage. It preserves the original learning/event IDs and
provenance while presenting a bounded cross-store recall view.
"""

from __future__ import annotations

import importlib.util
import json
import threading
from pathlib import Path
from typing import Any, Callable


MAX_RECALL_BUDGET_CHARS = 32_000
MAX_RECALL_QUERY_CHARS = 240
MAX_AUTHORIZED_SCOPES = 64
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
    """Dispatch through the original learning API without reshaping its result."""
    if not isinstance(payload, (dict, type(None))):
        return {"status": "refused", "code": "invalid_input"}
    try:
        # Validate the exact original five-field scope here so no adapter caller
        # can use this wrapper to infer, widen, or alias an authorized scope.
        _learning_module()._normalize_scope(scope)
    except Exception:
        return {"status": "refused", "code": "scope_invalid"}
    return _learning_module().dispatch(Path(root), scope, operation, payload or {})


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
            or not 1 <= budget_chars <= MAX_RECALL_BUDGET_CHARS):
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
    for item in items:
        cost = _rendered_size(item)
        if used_chars + cost <= budget_chars:
            returned.append(item)
            used_chars += cost
        else:
            diagnostics["omitted_count"] += 1
            diagnostics["omitted_ids"].append(item.get("id"))
    if diagnostics["errors"]:
        diagnostics["status"] = "partial_error"
    elif diagnostics["omitted_count"]:
        diagnostics["status"] = "budget_limited"
    elif not returned:
        diagnostics["status"] = "no_match_in_authorized_scopes"
    diagnostics["returned_count"] = len(returned)
    diagnostics["used_chars"] = used_chars
    return {"items": returned, "diagnostics": diagnostics}
