"""Read-only aggregation of acquired self states for one bound Nai persona.

Each source scope remains in its original physical catalog. Production scope
roots are enumerated from the canonical owner binding; fixture profiles default
to the requested scope only. This module never discovers roots by scanning.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import importlib.util
import json
import re
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any, Iterator


PERSONA_ID = "wakaba_mutsumi"
SHARING_POLICY = "nai-derived-self-v1"
MAX_ITEMS = 3
MAX_CHARS = 900
MAX_SITUATION_CHARS = 500
_ALLOWED_DIMENSIONS = {"expression", "understanding", "preference"}
_JSON_SEPARATORS = (",", ":")
_PLUGIN_LOAD_LOCK = threading.RLock()

# Tests may patch this resolver only while using a marked disposable profile.
# It is deliberately not a public argument and is never consulted in production.
_fixture_binding_provider = None


class PersonaSelfUnavailable(RuntimeError):
    pass


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=_JSON_SEPARATORS)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _path(value: str | Path) -> Path:
    if not isinstance(value, (str, Path)):
        raise PersonaSelfUnavailable("root_invalid")
    raw = Path(value).absolute()
    try:
        resolved = raw.resolve(strict=True)
    except OSError as exc:
        raise PersonaSelfUnavailable("root_unavailable") from exc
    if raw != resolved or not resolved.is_dir():
        raise PersonaSelfUnavailable("root_unbound")
    return resolved


def _normalize_scope(scope: Any) -> dict[str, str]:
    from companion_growth_store import normalize_scope

    try:
        _, encoded = normalize_scope(scope)
        value = json.loads(encoded)
    except Exception as exc:
        raise PersonaSelfUnavailable("scope_invalid") from exc
    if value.get("personaId") != PERSONA_ID:
        raise PersonaSelfUnavailable("scope_persona_mismatch")
    return value


def _is_fixture_profile(root: Path) -> Path | None:
    for parent in (root, *root.parents):
        marker = parent / ".gptniang-test-profile"
        try:
            if marker.is_file() and not marker.is_symlink() and marker.resolve(strict=True) == marker:
                return parent
        except OSError:
            return None
    return None


@contextmanager
def _plugin_scope_api(project_root: Path) -> Iterator[tuple[Any, Any]]:
    """Load the existing plugin binding registry without leaving import aliases."""
    plugin_dir = project_root / "plugins" / "gptniang-core"
    try:
        bridge_path = (plugin_dir / "bridge.py").resolve(strict=True)
        admin_path = (plugin_dir / "admin_config.py").resolve(strict=True)
    except OSError as exc:
        raise PersonaSelfUnavailable("plugin_binding_unavailable") from exc
    with _PLUGIN_LOAD_LOCK:
        previous_bridge = sys.modules.get("bridge")
        previous_bridge_path = getattr(previous_bridge, "__file__", None)
        if previous_bridge is not None:
            try:
                if Path(previous_bridge_path).resolve(strict=True) != bridge_path:
                    raise PersonaSelfUnavailable("plugin_binding_conflict")
                bridge_module = previous_bridge
            except (TypeError, OSError) as exc:
                raise PersonaSelfUnavailable("plugin_binding_conflict") from exc
            owns_bridge_alias = False
        else:
            spec = importlib.util.spec_from_file_location("bridge", bridge_path)
            if spec is None or spec.loader is None:
                raise PersonaSelfUnavailable("plugin_binding_unavailable")
            bridge_module = importlib.util.module_from_spec(spec)
            sys.modules["bridge"] = bridge_module
            owns_bridge_alias = True
            try:
                spec.loader.exec_module(bridge_module)
            except Exception as exc:
                sys.modules.pop("bridge", None)
                raise PersonaSelfUnavailable("plugin_binding_unavailable") from exc

        alias = f"_companion_persona_self_admin_{id(threading.current_thread())}"
        admin_spec = importlib.util.spec_from_file_location(alias, admin_path)
        if admin_spec is None or admin_spec.loader is None:
            if owns_bridge_alias:
                sys.modules.pop("bridge", None)
            raise PersonaSelfUnavailable("plugin_binding_unavailable")
        admin_module = importlib.util.module_from_spec(admin_spec)
        sys.modules[alias] = admin_module
        try:
            admin_spec.loader.exec_module(admin_module)
            yield admin_module, bridge_module
        except PersonaSelfUnavailable:
            raise
        except Exception as exc:
            raise PersonaSelfUnavailable("plugin_binding_unavailable") from exc
        finally:
            sys.modules.pop(alias, None)
            if owns_bridge_alias and sys.modules.get("bridge") is bridge_module:
                sys.modules.pop("bridge", None)


def _production_scope_bindings(project_root: Path, profile_root: Path) -> list[dict[str, Any]]:
    """Return scope/root pairs from the existing canonical route binding only."""
    with _plugin_scope_api(project_root) as (admin, bridge_module):
        try:
            rows = admin.available_scopes(project_root, profile_root)
            bridge = bridge_module.CompanionBridge(project_root, profile_root, surface="owner")
        except Exception as exc:
            raise PersonaSelfUnavailable("scope_binding_unavailable") from exc

        bindings: list[dict[str, Any]] = []
        for route_id, row in rows.items():
            if not isinstance(row, dict):
                continue
            root = _path(row.get("root"))
            session = row.get("session")
            if not isinstance(session, str) or not session:
                continue
            if row.get("kind") == "private":
                peer, bot = row.get("peer"), row.get("bot")
                if not isinstance(peer, str) or not peer or not isinstance(bot, str) or not bot:
                    continue
                scope = {"personaId": PERSONA_ID, "sessionId": session, "kind": "private",
                         "conversationId": peer, "botId": bot}
            elif row.get("kind") == "group":
                try:
                    binding = bridge._resolve_route(route_id, require_active=False)
                    config = binding["config"]
                    if _path(binding["runtime_root"]) != root or binding["session_id"] != session:
                        continue
                    group_id, bot = config.get("group_id"), config.get("bot_id")
                except Exception:
                    continue
                if (not isinstance(group_id, str) or not re.fullmatch(r"[1-9][0-9]*", group_id)
                        or not isinstance(bot, str) or not re.fullmatch(r"[1-9][0-9]*", bot)):
                    continue
                scope = {"personaId": PERSONA_ID, "sessionId": session, "kind": "group",
                         "conversationId": group_id, "botId": bot}
            else:
                continue
            bindings.append({"scope": _normalize_scope(scope), "root": root})

        # The only desktop binding is the existing fixed owner desktop chat.
        # Its catalog lives at the canonical PROFILE_ROOT alongside owner-private.
        try:
            desktop_path = project_root / "plugins" / "gptniang-core" / "desktop_hook.py"
            spec = importlib.util.spec_from_file_location("_companion_persona_self_desktop", desktop_path)
            if spec is None or spec.loader is None:
                raise PersonaSelfUnavailable("desktop_binding_unavailable")
            desktop = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(desktop)
            if (Path(desktop.PROJECT_ROOT).resolve(strict=True) == project_root
                    and Path(desktop.PROFILE_ROOT).resolve(strict=True) == profile_root):
                desktop_scope = {"personaId": PERSONA_ID, "sessionId": desktop.OWNER_SESSION_ID,
                                 "kind": "desktop", "conversationId": desktop.TARGET_SESSION_ID,
                                 "botId": "nai"}
                bindings.append({"scope": _normalize_scope(desktop_scope), "root": profile_root})
        except PersonaSelfUnavailable:
            raise
        except Exception as exc:
            raise PersonaSelfUnavailable("desktop_binding_unavailable") from exc
        return bindings


def _trusted_scope_bindings(root: Path, target_scope: dict[str, str]) -> list[dict[str, Any]]:
    fixture_profile = _is_fixture_profile(root)
    if fixture_profile is not None:
        provider = _fixture_binding_provider
        if provider is None:
            return [{"scope": target_scope, "root": root}]
        try:
            bindings = provider(root, target_scope)
        except Exception as exc:
            raise PersonaSelfUnavailable("fixture_binding_unavailable") from exc
        if not isinstance(bindings, list) or not bindings:
            raise PersonaSelfUnavailable("fixture_binding_unavailable")
        checked = []
        for binding in bindings:
            if not isinstance(binding, dict) or set(binding) != {"scope", "root"}:
                raise PersonaSelfUnavailable("fixture_binding_invalid")
            bound_root = _path(binding["root"])
            scope = _normalize_scope(binding["scope"])
            if fixture_profile not in (bound_root, *bound_root.parents):
                raise PersonaSelfUnavailable("fixture_binding_outside_profile")
            checked.append({"scope": scope, "root": bound_root})
        return checked

    try:
        import companion_persona_core as core
        PROJECT_ROOT, PROFILE_ROOT = core.PROJECT_ROOT, core.PROFILE_ROOT
        expected_core = (Path(PROJECT_ROOT) / "tools" / "companion-runtime" / "companion_persona_core.py").resolve(strict=True)
        if Path(core.__file__).resolve(strict=True) != expected_core:
            raise PersonaSelfUnavailable("canonical_persona_module_mismatch")
        project_root = Path(PROJECT_ROOT).resolve(strict=True)
        profile_root = Path(PROFILE_ROOT).resolve(strict=True)
    except Exception as exc:
        raise PersonaSelfUnavailable("canonical_profile_unavailable") from exc
    actual_root = _path(root)
    if actual_root != profile_root:
        try:
            actual_root.relative_to(project_root)
        except ValueError as exc:
            raise PersonaSelfUnavailable("root_unbound") from exc
    bindings = _production_scope_bindings(project_root, profile_root)
    trusted_roots = {profile_root, *(_path(item["root"]) for item in bindings)}
    if actual_root not in trusted_roots:
        raise PersonaSelfUnavailable("root_unbound")
    return bindings


def _scope_key(scope: dict[str, str]) -> str:
    from companion_growth_store import normalize_scope

    return normalize_scope(scope)[0]


def _clean_item(raw: Any) -> dict[str, Any] | None:
    allowed = {"state_id", "revision", "dimension", "statement", "applicability", "stability", "visibility"}
    if not isinstance(raw, dict) or set(raw) != allowed:
        return None
    if (not isinstance(raw.get("state_id"), str) or not raw["state_id"]
            or type(raw.get("revision")) is not int or raw["revision"] < 1
            or raw.get("dimension") not in _ALLOWED_DIMENSIONS
            or not isinstance(raw.get("statement"), str) or not raw["statement"].strip()
            or raw.get("stability") not in {"tentative", "established"}
            or raw.get("visibility") not in {"persona", "source_scope"}
            or not isinstance(raw.get("applicability"), dict)):
        return None
    return {key: raw[key] for key in (
        "state_id", "revision", "dimension", "statement", "applicability", "stability", "visibility")}


def _result(status: str, items: list[dict[str, Any]], diagnostics: dict[str, int],
            *, persona_id: str = PERSONA_ID, max_chars: int = MAX_CHARS) -> dict[str, Any]:
    public_items = [dict(item) for item in items]
    revision = _digest(public_items)
    result = {"status": status, "persona_id": persona_id, "revision": revision,
              "items": public_items, "diagnostics": diagnostics}
    while public_items and len(_canonical(result)) > max_chars:
        public_items.pop()
        revision = _digest(public_items)
        result = {"status": status, "persona_id": persona_id, "revision": revision,
                  "items": public_items, "diagnostics": diagnostics}
    if len(_canonical(result)) > max_chars:
        # Keep the status and fixed-size diagnostic rather than silently omit it.
        result = {"status": status, "persona_id": persona_id, "revision": _digest([]),
                  "items": [], "diagnostics": diagnostics}
    return result


def read_persona_self(root: str | Path, target_scope: dict[str, Any], situation: str,
                      max_chars: int = MAX_CHARS, limit: int = MAX_ITEMS) -> dict[str, Any]:
    """Read one bounded persona projection from currently trusted scope catalogs.

    Private facts and source-scope states remain in their original scope. An
    unbound caller can read its exact root/scope only. Tests that need a second
    physical fixture catalog patch the private fixture binding provider.
    """
    try:
        target_root = _path(root)
        target = _normalize_scope(target_scope)
    except PersonaSelfUnavailable:
        return _result("unavailable", [], {"catalogs_considered": 0, "catalogs_read": 0,
                      "catalogs_unavailable": 1, "invalid_items": 0, "scope_conflicts": 0,
                      "unbound_local_only": 0}, max_chars=max_chars
                      if type(max_chars) is int and 100 <= max_chars <= MAX_CHARS else MAX_CHARS)
    if (not isinstance(situation, str) or type(max_chars) is not int or not 100 <= max_chars <= MAX_CHARS
            or type(limit) is not int or not 1 <= limit <= MAX_ITEMS):
        return _result("unavailable", [], {"catalogs_considered": 0, "catalogs_read": 0,
                      "catalogs_unavailable": 1, "invalid_items": 0, "scope_conflicts": 0,
                      "unbound_local_only": 0})
    situation = situation.strip()[:MAX_SITUATION_CHARS] or "一般情境"
    unbound_local_only = False
    try:
        bindings = _trusted_scope_bindings(target_root, target)
    except Exception:
        bindings = [{"scope": target, "root": target_root}]
        unbound_local_only = True

    target_key = _scope_key(target)
    if not any(_scope_key(binding["scope"]) == target_key and binding["root"] == target_root
               for binding in bindings):
        bindings = [{"scope": target, "root": target_root}]
        unbound_local_only = True

    # Import once, then let the store validate each catalog's original event/hash.
    try:
        import companion_growth_store as growth
        expected_store = (Path(__file__).resolve(strict=True).parent / "companion_growth_store.py").resolve(strict=True)
        if Path(growth.__file__).resolve(strict=True) != expected_store:
            raise PersonaSelfUnavailable("growth_store_module_mismatch")
    except Exception:
        return _result("unavailable", [], {"catalogs_considered": len(bindings), "catalogs_read": 0,
                      "catalogs_unavailable": len(bindings), "invalid_items": 0, "scope_conflicts": 0,
                      "unbound_local_only": int(unbound_local_only)}, max_chars=max_chars)

    unique_bindings: dict[tuple[str, str], dict[str, Any]] = {}
    for binding in bindings:
        scope = _normalize_scope(binding["scope"])
        bound_root = _path(binding["root"])
        unique_bindings[(_scope_key(scope), str(bound_root))] = {"scope": scope, "root": bound_root}
    diagnostics = {"catalogs_considered": len(unique_bindings), "catalogs_read": 0,
                   "catalogs_unavailable": 0, "invalid_items": 0, "scope_conflicts": 0,
                   "unbound_local_only": int(unbound_local_only)}
    per_state: dict[tuple[str, str], dict[str, Any]] = {}
    relevance_by_state: dict[tuple[str, str], int] = {}
    state_scopes: dict[str, set[str]] = {}

    for (source_key, _), binding in unique_bindings.items():
        source_scope, source_root = binding["scope"], binding["root"]
        source_is_target = source_key == target_key
        authorized = [target] if source_is_target else [target, source_scope]
        try:
            readback = growth.read_acquired_self(source_root, target_scope=target,
                authorized_source_scopes=authorized, situation=situation,
                max_chars=MAX_CHARS, limit=MAX_ITEMS)
        except Exception:
            diagnostics["catalogs_unavailable"] += 1
            continue
        if not isinstance(readback, dict) or readback.get("status") != "ok" or not isinstance(readback.get("items"), list):
            diagnostics["catalogs_unavailable"] += 1
            continue
        diagnostics["catalogs_read"] += 1
        for raw in readback["items"]:
            item = _clean_item(raw)
            if item is None:
                diagnostics["invalid_items"] += 1
                continue
            if item["visibility"] == "source_scope" and not source_is_target:
                continue
            if item["visibility"] == "persona" and item["dimension"] not in _ALLOWED_DIMENSIONS:
                continue
            identity = (source_key, item["state_id"])
            prior = per_state.get(identity)
            if prior is None or item["revision"] > prior["revision"]:
                per_state[identity] = item
                cues = item["applicability"].get("include_cues", []) + item["applicability"].get("situations", [])
                folded = situation.casefold()
                relevance_by_state[identity] = sum(
                    1 for cue in cues if isinstance(cue, str) and cue.casefold() in folded)
            state_scopes.setdefault(item["state_id"], set()).add(source_key)

    collisions = {state_id for state_id, scopes in state_scopes.items() if len(scopes) > 1}
    diagnostics["scope_conflicts"] = len(collisions)
    if collisions:
        per_state = {identity: item for identity, item in per_state.items() if identity[1] not in collisions}

    items = list(per_state.items())
    items.sort(key=lambda pair: (pair[1]["stability"] == "established",
                                 relevance_by_state.get(pair[0], 0), pair[1]["state_id"]), reverse=True)
    items = [item for _, item in items]
    items = items[:limit]
    if diagnostics["catalogs_unavailable"]:
        status = "partial" if diagnostics["catalogs_read"] else "unavailable"
    elif unbound_local_only:
        status = "partial"
    else:
        status = "ok"
    result = _result(status, items, diagnostics, max_chars=max_chars)
    # Preserve the read_acquired_self wire shape while bounding the extra counters too.
    return result


def resolve_persona_self_sources(root: str | Path, target_scope: dict[str, Any],
                                 refs: list[dict[str, Any]], situation: str | None = None) -> dict[str, Any]:
    """Resolve assembled public refs back to their trusted source catalogs.

    This is an internal host-side API. Returned roots and source scopes must
    never be included in model context or public receipts. Every ref is checked
    against the current source projection before a caller records assembly or
    observes later use.
    """
    empty = {"status": "unavailable", "bindings": [], "diagnostics": {"resolved": 0,
             "unresolved": 0, "catalogs_unavailable": 0}}
    try:
        target_root = _path(root)
        target = _normalize_scope(target_scope)
        if ((situation is not None and (not isinstance(situation, str) or not situation.strip()))
                or not isinstance(refs, list)
                or not 1 <= len(refs) <= MAX_ITEMS):
            return empty
        wanted: dict[tuple[str, int], None] = {}
        for ref in refs:
            if (not isinstance(ref, dict) or set(ref) != {"state_id", "revision"}
                    or not isinstance(ref["state_id"], str) or not ref["state_id"]
                    or type(ref["revision"]) is not int or ref["revision"] < 1):
                return empty
            identity = (ref["state_id"], ref["revision"])
            if identity in wanted:
                return empty
            wanted[identity] = None
        if situation is not None:
            projection = read_persona_self(target_root, target, situation, max_chars=MAX_CHARS, limit=MAX_ITEMS)
            if projection.get("status") not in {"ok", "partial"}:
                return empty
            visible = {(item["state_id"], item["revision"]) for item in projection.get("items", [])
                       if isinstance(item, dict)}
            if any(identity not in visible for identity in wanted):
                return {"status": "stale_or_unbound", "bindings": [],
                        "diagnostics": {"resolved": 0, "unresolved": len(wanted),
                                        "catalogs_unavailable": 0}}
        try:
            bindings = _trusted_scope_bindings(target_root, target)
        except Exception:
            bindings = [{"scope": target, "root": target_root}]
        target_key = _scope_key(target)
        if not any(_scope_key(binding["scope"]) == target_key and _path(binding["root"]) == target_root
                   for binding in bindings):
            bindings = [{"scope": target, "root": target_root}]

        # Re-read through the growth store's source/hash, policy, and scope
        # validators. Projection alone has no source identity in its public shape.
        import companion_growth_store as growth
        expected_store = (Path(__file__).resolve(strict=True).parent / "companion_growth_store.py").resolve(strict=True)
        if Path(growth.__file__).resolve(strict=True) != expected_store:
            return empty
        found: dict[tuple[str, int], dict[str, Any]] = {}
        unavailable = 0
        scope_hits: dict[str, set[str]] = {}
        for binding in bindings:
            source_scope = _normalize_scope(binding["scope"])
            source_key = _scope_key(source_scope)
            source_root = _path(binding["root"])
            try:
                connection = _readonly_growth_connection(source_root)
                try:
                    candidate_ids = {candidate_id for candidate_id, _ in wanted}
                    for candidate_id in candidate_ids:
                        current = growth.get_candidate(connection, source_scope, candidate_id, read_only=True)
                        if (not current or current.get("kind") != "acquired_self"
                                or current.get("state") not in {"trial", "retained"}
                                or current.get("review_required")):
                            continue
                        self_state = ((current.get("metadata") or {}).get("self_state")
                                      if isinstance(current.get("metadata"), dict) else None)
                        if not isinstance(self_state, dict):
                            continue
                        if (self_state.get("dimension") not in _ALLOWED_DIMENSIONS
                                or self_state.get("stability") not in {"tentative", "established"}
                                or not isinstance(self_state.get("statement"), str)
                                or not self_state["statement"].strip()
                                or not isinstance(self_state.get("applicability"), dict)):
                            continue
                        if self_state.get("visibility") == "persona":
                            if (self_state.get("persona_visibility_verified") is not True
                                    or self_state.get("sharing_policy") != SHARING_POLICY):
                                continue
                        elif self_state.get("visibility") == "source_scope":
                            if source_key != target_key:
                                continue
                        else:
                            continue
                        metadata = current.get("metadata") or {}
                        try:
                            growth._validate_source(connection, source_key, metadata["source_event_id"],
                                                    metadata["source_hash"])
                            evidence_refs = metadata.get("evidence_refs", [])
                            if not isinstance(evidence_refs, list):
                                continue
                            for evidence_ref in evidence_refs:
                                growth._validate_source(connection, source_key, evidence_ref["event_id"],
                                                        evidence_ref["source_hash"])
                        except (KeyError, TypeError, growth.GrowthStoreError):
                            continue
                        identity = (candidate_id, current.get("revision"))
                        if identity in wanted:
                            scope_hits.setdefault(candidate_id, set()).add(source_key)
                            found[identity] = {"root": str(source_root), "source_scope": source_scope,
                                "source_scope_key": source_key, "state_id": candidate_id,
                                "revision": current.get("revision"), "shared": source_key != target_key}
                finally:
                    connection.close()
            except Exception:
                unavailable += 1
                continue
        collisions = {state_id for state_id, keys in scope_hits.items() if len(keys) > 1}
        result = [found[identity] for identity in wanted if identity in found and identity[0] not in collisions]
        unresolved = len(wanted) - len(result)
        if unresolved:
            return {"status": "partial" if unavailable else "stale_or_unbound", "bindings": [],
                    "diagnostics": {"resolved": len(result), "unresolved": unresolved,
                                    "catalogs_unavailable": unavailable}}
        return {"status": "ok", "bindings": result,
                "diagnostics": {"resolved": len(result), "unresolved": 0,
                                "catalogs_unavailable": unavailable}}
    except Exception:
        return empty


def shared_request_id(target_scope: dict[str, Any], request_id: str) -> str:
    """Derive the source-catalog receipt key for a cross-scope assembly."""
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}", request_id):
        raise PersonaSelfUnavailable("request_id_invalid")
    target_key = _scope_key(_normalize_scope(target_scope))
    digest = hashlib.sha256((target_key + "\0" + request_id).encode("utf-8")).hexdigest()
    return "shared_" + digest


def _readonly_growth_connection(source_root: Path):
    import companion_growth_store as growth
    catalog = growth._catalog_module()
    database = Path(catalog._database_path(source_root, create=False))
    if database.is_symlink() or not database.is_file():
        raise PersonaSelfUnavailable("catalog_unavailable")
    return sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10.0)
