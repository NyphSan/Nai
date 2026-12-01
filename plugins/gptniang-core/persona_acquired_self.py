"""Owner-facing acquired-self projection and CAS correction adapter."""
from __future__ import annotations

from contextlib import closing
import json
import re
import sys
from pathlib import Path
from typing import Any

_STATE_ID = re.compile(r"^[0-9a-f]{32}$")


def _runtime(project: str | Path) -> None:
    path = str(Path(project) / "tools/companion-runtime")
    if path not in sys.path:
        sys.path.insert(0, path)


def _items_for_route(project: str | Path, root: str | Path, scope: dict[str, Any]) -> list[dict[str, Any]]:
    _runtime(project)
    import companion_memory_catalog as catalog
    import companion_growth_store as growth
    from persona_growth import _basis

    database = catalog._database_path(Path(root), create=False)
    if not database.is_file():
        return []
    with closing(catalog._connect_readonly(database)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='growth_candidates'").fetchone() is None:
            return []
        scope_key, _ = growth.normalize_scope(scope)
        rows = growth.list_candidates(conn, scope, limit=200, read_only=True)
        output = []
        for row in rows:
            if (row.get("kind") != "acquired_self" or row.get("state") not in {"trial", "retained"}
                    or row.get("review_required")):
                continue
            metadata = row.get("metadata")
            self_state = metadata.get("self_state") if isinstance(metadata, dict) else None
            if not isinstance(self_state, dict):
                continue
            if self_state.get("visibility") == "persona" and self_state.get("persona_visibility_verified") is not True:
                continue
            state_shape_ok = (self_state.get("dimension") in {"understanding", "preference", "expression"}
                              and self_state.get("stability") in {"tentative", "established"}
                              and self_state.get("visibility") in {"source_scope", "persona"}
                              and isinstance(self_state.get("applicability"), dict))
            basis = _basis(conn, scope_key, row)
            revision_rows = conn.execute("""SELECT revision,action,actor,snapshot_json,created_at
                FROM growth_revisions WHERE scope_key=? AND candidate_id=? ORDER BY revision DESC LIMIT 4""",
                (scope_key, row["candidate_id"])).fetchall()
            history = []
            for revision, action, actor, snapshot_json, created_at in revision_rows:
                try:
                    snapshot = json.loads(snapshot_json)
                except (TypeError, json.JSONDecodeError):
                    snapshot = {}
                entry = {"revision": revision, "action": action, "actor": actor, "at": created_at}
                if (isinstance(snapshot, dict) and snapshot.get("candidate_id") == row["candidate_id"]
                        and snapshot.get("revision") == revision and snapshot.get("kind") == "acquired_self"
                        and isinstance(snapshot.get("summary"), str)):
                    entry["summary"] = snapshot["summary"]
                history.append(entry)
            sources = basis.get("sources", []) if isinstance(basis, dict) else []
            from companion_learning_usage import list_usage
            usage_rows = list_usage(conn, scope, candidate_id=row["candidate_id"], limit=20)
            usage = [{"revision": entry.get("revision"), "stage": entry.get("stage"),
                      "outcome": entry.get("outcome"), "receipt": bool(entry.get("receipt_id")),
                      "at": entry.get("created_at")} for entry in usage_rows]
            output.append({
                "state_id": row["candidate_id"],
                "revision": row["revision"],
                "statement": self_state.get("statement") if state_shape_ok and self_state.get("statement") == row.get("summary") else None,
                "sync_status": "ok" if state_shape_ok and self_state.get("statement") == row.get("summary") else "inconsistent",
                "dimension": self_state.get("dimension"),
                "stability": self_state.get("stability"),
                "visibility": self_state.get("visibility"),
                "applicability": self_state.get("applicability") if isinstance(self_state.get("applicability"), dict) else {},
                "state": row.get("state"),
                "updated_at": history[0].get("at") if history and isinstance(history[0], dict) else row.get("updated_at"),
                "history": [{key: entry[key] for key in ("revision", "action", "actor", "at", "summary") if key in entry}
                            for entry in history[:3] if isinstance(entry, dict)],
                "basis": [{key: source[key] for key in ("status", "at", "excerpt") if key in source}
                          for source in sources[:6] if isinstance(source, dict)],
                "later_use": usage,
                "_route": None,
                "_candidate_id": row["candidate_id"],
                "_kind": row.get("kind"),
            })
        return output


def acquired_self(project: str | Path, routes: dict[str, tuple], payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    """Aggregate the owner's verified acquired-self records; route stays server-side.

    routes maps a trusted route key to (label, runtime_root, normalized_scope),
    as returned by the existing visible-panel binding resolver.
    """
    _runtime(project)
    from companion_acquired_self import self_growth_released
    if not self_growth_released():
        if payload is not None:
            return 409, {"status": "not_released", "error": "acquired_self_not_released"}
        return 200, {"status": "not_released", "released": False, "items": []}
    if not isinstance(routes, dict):
        return 503, {"error": "bindings_unavailable"}

    if payload is None:
        items: list[dict[str, Any]] = []
        failures = 0
        for route_key, binding in routes.items():
            if (not isinstance(route_key, str) or not isinstance(binding, tuple) or len(binding) != 3
                    or not isinstance(binding[2], dict)):
                failures += 1
                continue
            _, root, scope = binding
            try:
                current = _items_for_route(project, root, scope)
            except Exception:
                failures += 1
                continue
            for item in current:
                item["_route"] = route_key
                items.append(item)
        if failures and not items:
            return 503, {"error": "acquired_self_unavailable"}
        items.sort(key=lambda item: (item.get("updated_at") or "", item.get("state_id") or ""), reverse=True)
        # Route and raw candidate metadata are private dispatch details, never UI fields.
        public = [{key: value for key, value in item.items() if not key.startswith("_")} for item in items[:36]]
        return 200, {"status": "partial" if failures else "ok" if public else "empty",
                     "released": True, "items": public}

    if not isinstance(payload, dict) or set(payload) != {"state_id", "revision", "summary"}:
        return 400, {"error": "invalid_request"}
    state_id, revision, summary = payload.get("state_id"), payload.get("revision"), payload.get("summary")
    if (not isinstance(state_id, str) or not _STATE_ID.fullmatch(state_id) or type(revision) is not int
            or revision < 1 or not isinstance(summary, str) or not summary.strip() or len(summary.strip()) > 240):
        return 400, {"error": "invalid_request"}

    matches = []
    for route_key, binding in routes.items():
        if not isinstance(binding, tuple) or len(binding) != 3:
            continue
        _, root, scope = binding
        try:
            for item in _items_for_route(project, root, scope):
                if item["state_id"] == state_id:
                    matches.append((route_key, root, scope, item))
        except Exception:
            continue
    if len(matches) != 1:
        return (404 if not matches else 409), {"error": "state_unavailable" if not matches else "state_scope_ambiguous"}
    route_key, root, scope, item = matches[0]
    if item.get("_kind") != "acquired_self" or item.get("sync_status") != "ok":
        return 409, {"error": "acquired_self_state_inconsistent"}
    if item.get("revision") != revision:
        return 409, {"error": "revision_conflict"}

    _runtime(project)
    from persona_growth import grow
    status, result = grow(project, root, scope, {
        "candidate_id": state_id,
        "revision": revision,
        "action": "modify",
        "summary": summary.strip(),
    })
    if status == 200 and isinstance(result, dict):
        return status, result
    return status, result if isinstance(result, dict) else {"error": "correction_failed"}
