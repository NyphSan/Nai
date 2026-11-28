"""Read-only daily experience projection for the explicitly authorized owner.

The view reads only current, settled candidate summaries from the canonical
owner catalog. It never returns event JSON or scope identifiers and has no
model, service, or write path.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable


MAX_PAGE_SIZE = 20
MAX_QUERY_CHARS = 120
MAX_OFFSET = 10000
MAX_SUMMARY_CHARS = 360
MAX_SOURCE_ID_CHARS = 160
SETTLEMENT_REASONS = (
    "retained",
    "no_durable_value",
    "unreadable_material",
    "unclear_attribution",
    "not_retained_unspecified",
    "other",
    "historical_reason_unavailable",
)
_CURSOR_PREFIX = "d1:"


def _load_module(path: Path, module_name: str) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError("owner catalog reader unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


def _desktop_constants() -> Any:
    plugin_dir = Path(__file__).resolve().parent
    try:
        return _load_module(plugin_dir / "desktop_hook.py", "_persona_daily_desktop_hook")
    except Exception as exc:
        raise RuntimeError("owner binding unavailable") from exc


def _read_config_keys(path: Path, allowed: set[str]) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
        raise RuntimeError("owner binding unavailable")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise RuntimeError("owner binding unavailable")
    return {key: value[key] for key in allowed if key in value}


def _resolve_binding() -> tuple[Path, list[tuple[str, str, str]]]:
    """Resolve the fixed owner profile and its two exact permitted scopes.

    Returned scope hashes remain internal to this module. Only the small set of
    binding keys needed from the existing owner worker/QQ configuration is read.
    """
    desktop = _desktop_constants()
    profile_root = Path(desktop.PROFILE_ROOT)
    owner_session = desktop.OWNER_SESSION_ID
    desktop_session = desktop.TARGET_SESSION_ID
    worker = _read_config_keys(profile_root / "worker-private.json", {"thread_id"})
    route = _read_config_keys(profile_root / "qq-private.json", {"thread_id", "master_qq", "bot_qq"})
    if (worker.get("thread_id") != owner_session
            or route.get("thread_id") != owner_session
            or not isinstance(route.get("master_qq"), str) or not route["master_qq"].strip()
            or not isinstance(route.get("bot_qq"), str) or not route["bot_qq"].strip()):
        raise RuntimeError("owner binding unavailable")

    learning = _load_module(
        Path(desktop.PROJECT_ROOT) / "tools" / "companion-runtime" / "companion_learning.py",
        "_persona_daily_learning",
    )
    common = {"personaId": "wakaba_mutsumi", "sessionId": owner_session}
    scope_specs = [
        ("owner_private", {**common, "kind": "private", "conversationId": route["master_qq"],
                            "botId": route["bot_qq"]}),
        ("owner_desktop", {**common, "kind": "desktop", "conversationId": desktop_session,
                            "botId": "nai"}),
    ]
    scopes = []
    for label, scope in scope_specs:
        key, encoded = learning._normalize_scope(scope)
        scopes.append((label, key, encoded))
    return profile_root, scopes


def _connect_catalog(profile_root: Path) -> sqlite3.Connection:
    desktop = _desktop_constants()
    catalog = _load_module(
        Path(desktop.PROJECT_ROOT) / "tools" / "companion-runtime" / "companion_memory_catalog.py",
        "_persona_daily_catalog",
    )
    path = catalog._database_path(profile_root, create=False)
    connection = catalog._connect_readonly(path)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _query_fingerprint(query: str) -> str:
    return hashlib.sha256(query.casefold().encode("utf-8")).hexdigest()[:16]


def _encode_cursor(offset: int, query: str) -> str:
    payload = f"{_query_fingerprint(query)}:{offset}".encode("ascii")
    return _CURSOR_PREFIX + base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str | None, query: str) -> int | None:
    if cursor is None:
        return 0
    if not isinstance(cursor, str) or not cursor.startswith(_CURSOR_PREFIX):
        return None
    token = cursor[len(_CURSOR_PREFIX):]
    try:
        text = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("ascii")
        fingerprint, raw_offset = text.split(":", 1)
        if fingerprint != _query_fingerprint(query):
            return None
        value = int(raw_offset)
        return value if 0 <= value <= MAX_OFFSET else None
    except (ValueError, UnicodeError):
        return None


def _settlement_label(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return "historical_reason_unavailable"
    return value if value in SETTLEMENT_REASONS else "other"


def _validate_catalog(connection: sqlite3.Connection, owner_session: str) -> bool:
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?, ?, ?, ?) ",
        ("meta", "learning_scopes", "experience_events", "experience_candidates"),
    )}
    if tables != {"meta", "learning_scopes", "experience_events", "experience_candidates"}:
        return False
    row = connection.execute("SELECT value FROM meta WHERE key='thread_id'").fetchone()
    return bool(row and row[0] == owner_session)


def _existing_scopes(
    connection: sqlite3.Connection,
    scope_specs: list[tuple[str, str, str]],
) -> list[tuple[str, str]]:
    accepted: list[tuple[str, str]] = []
    for label, key, encoded in scope_specs:
        row = connection.execute("SELECT scope_json FROM learning_scopes WHERE scope_key=?", (key,)).fetchone()
        if row is not None and row[0] == encoded:
            accepted.append((label, key))
    return accepted


def _query_clause(query: str) -> tuple[str, list[str]]:
    if not query:
        return "", []
    needle = query.casefold()
    return (" AND c.summary<>coalesce(json_extract(CASE WHEN json_valid(e.event_json) THEN e.event_json ELSE '{}' END,'$.facts'),'')"
            " AND c.summary NOT LIKE '对方说：%'"
            " AND (instr(lower(c.summary),?)>0 OR instr(lower(coalesce(json_extract(CASE WHEN json_valid(e.event_json) THEN e.event_json ELSE '{}' END,'$.event_kind'),'')),?)>0)"), [needle, needle]


def list_owner_daily_experiences(
    *,
    authorize_owner: Callable[[], bool],
    query: str | None = None,
    cursor: str | None = None,
    page_size: int = 10,
) -> dict[str, Any]:
    """List/search the owner's current settled experiences in two fixed scopes.

    ``authorize_owner`` is a required host-side check, called for every request
    before configuration or catalog access. ``query`` is a literal substring
    filter over the saved summary and event kind; it does not call a model.
    """
    empty: dict[str, Any] = {
        "status": "empty", "items": [], "candidate_count": 0, "next_cursor": None,
        "covered_scopes": [], "settlement_reasons": {},
        "historical_reason_unknown_count": 0, "errors": [],
    }
    if not callable(authorize_owner):
        return {**empty, "status": "denied", "errors": ["owner authorization required"]}
    try:
        if authorize_owner() is not True:
            return {**empty, "status": "denied", "errors": ["owner authorization denied"]}
    except Exception:
        return {**empty, "status": "denied", "errors": ["owner authorization unavailable"]}

    if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1:
        return {**empty, "status": "invalid", "errors": ["page size invalid"]}
    if query is not None and not isinstance(query, str):
        return {**empty, "status": "invalid", "errors": ["query invalid"]}
    query = (query or "").strip()
    if len(query) > MAX_QUERY_CHARS:
        return {**empty, "status": "invalid", "errors": ["query too long"]}
    offset = _decode_cursor(cursor, query)
    if offset is None:
        return {**empty, "status": "invalid", "errors": ["cursor invalid"]}
    page_size = min(page_size, MAX_PAGE_SIZE)

    connection: sqlite3.Connection | None = None
    try:
        profile_root, scope_specs = _resolve_binding()
        desktop = _desktop_constants()
        connection = _connect_catalog(profile_root)
        if not _validate_catalog(connection, desktop.OWNER_SESSION_ID):
            return {**empty, "status": "unavailable", "errors": ["owner catalog unavailable"]}
        scopes = _existing_scopes(connection, scope_specs)
        if not scopes:
            return empty
        labels = {key: label for label, key in scopes}
        owner_actors = {key: (json.loads(encoded)["conversationId"] if label == "owner_private" else "owner")
                        for label, key, encoded in scope_specs}
        keys = [key for _, key in scopes]
        placeholders = ",".join("?" for _ in keys)
        query_sql, query_params = _query_clause(query)
        count_row = connection.execute(f"""SELECT COUNT(*)
            FROM experience_candidates c
            JOIN experience_events e ON e.scope_key=c.scope_key AND e.event_id=c.event_id
            WHERE c.scope_key IN ({placeholders}) AND c.state='current'
              AND e.state='settled' AND e.candidate_id=c.candidate_id
              AND e.source_hash=c.source_hash{query_sql}""", [*keys, *query_params]).fetchone()
        candidate_count = int(count_row[0] or 0)

        reason_rows = connection.execute(f"""SELECT
                CASE WHEN NOT json_valid(e.event_json) THEN 'historical_reason_unavailable'
                     ELSE COALESCE(json_extract(e.event_json,'$.settlement_reason'),
                                   'historical_reason_unavailable') END AS reason,
                COUNT(*)
            FROM experience_events e
            WHERE e.scope_key IN ({placeholders}) AND e.state='settled'
            GROUP BY 1""", keys).fetchall()
        reason_counts = {reason: 0 for reason in SETTLEMENT_REASONS}
        for raw_reason, count in reason_rows:
            reason_counts[_settlement_label(raw_reason)] += int(count)

        rows = connection.execute(f"""SELECT c.summary,c.revision,c.event_id,c.candidate_id,c.source_hash,
                json_extract(CASE WHEN json_valid(e.event_json) THEN e.event_json ELSE '{{}}' END,'$.event_kind'),
                json_extract(CASE WHEN json_valid(e.event_json) THEN e.event_json ELSE '{{}}' END,'$.occurred_at'),
                CASE WHEN NOT json_valid(e.event_json) THEN 'historical_reason_unavailable'
                     ELSE COALESCE(json_extract(e.event_json,'$.settlement_reason'),
                                   'historical_reason_unavailable') END,
                c.scope_key,c.created_at, prior.event_id,prior.revision,
                json_extract(CASE WHEN json_valid(e.event_json) THEN e.event_json ELSE '{{}}' END,'$.actor_id'),
                CASE WHEN c.summary=json_extract(CASE WHEN json_valid(e.event_json) THEN e.event_json ELSE '{{}}' END,'$.facts')
                          OR c.summary LIKE '对方说：%' THEN 1 ELSE 0 END
            FROM experience_candidates c
            JOIN experience_events e ON e.scope_key=c.scope_key AND e.event_id=c.event_id
            LEFT JOIN experience_candidates prior ON prior.scope_key=c.scope_key
              AND prior.candidate_id=c.supersedes_candidate_id AND prior.state='superseded'
            WHERE c.scope_key IN ({placeholders}) AND c.state='current'
              AND e.state='settled' AND e.candidate_id=c.candidate_id
              AND e.source_hash=c.source_hash{query_sql}
            ORDER BY coalesce(json_extract(CASE WHEN json_valid(e.event_json) THEN e.event_json ELSE '{{}}' END,'$.occurred_at'),c.created_at) DESC,
                     c.created_at DESC,c.event_id DESC
            LIMIT ? OFFSET ?""", [*keys, *query_params, page_size + 1, offset]).fetchall()

        has_more = len(rows) > page_size
        scanned_rows = rows[:page_size]
        rows = scanned_rows
        items = []
        for (summary, revision, event_id, candidate_id, source_hash, kind, occurred_at,
             reason, scope_key, _created_at, prior_event, prior_revision, actor, is_original) in rows:
            if not isinstance(summary, str) or type(revision) is not int or revision < 1:
                continue
            expected_id = hashlib.sha256(f"{scope_key}\0{event_id}\0{source_hash}".encode("utf-8")).hexdigest()[:32]
            if candidate_id != expected_id:
                continue
            withheld = bool(is_original)
            items.append({
                "scope": labels[scope_key],
                "summary": ("已保存的经历候选（原始消息不展示）" if withheld
                            else summary.strip()[:MAX_SUMMARY_CHARS]),
                "summary_status": "withheld_original_message" if withheld else "saved_summary",
                "type": kind if isinstance(kind, str) and kind in {"chat", "desktop", "tool_result", "exploration", "owner_correction"} else "unknown",
                "occurred_at": occurred_at[:80] if isinstance(occurred_at, str) else None,
                "source_id": event_id[:MAX_SOURCE_ID_CHARS] if isinstance(event_id, str) else "",
                "revision": revision,
                "correctable": actor == owner_actors[scope_key],
                "settlement_reason": _settlement_label(reason),
                **({"supersedes": {"source_id": prior_event[:MAX_SOURCE_ID_CHARS], "revision": prior_revision}}
                   if isinstance(prior_event, str) and type(prior_revision) is int
                   and prior_revision == revision - 1 else {}),
            })
        result = {
            "status": "ok" if items else "empty",
            "items": items,
            "candidate_count": candidate_count,
            "next_cursor": _encode_cursor(offset + len(scanned_rows), query) if has_more else None,
            "covered_scopes": [label for label, _ in scopes],
            "settlement_reasons": reason_counts,
            "historical_reason_unknown_count": reason_counts["historical_reason_unavailable"],
            "errors": [],
        }
        return result
    except (OSError, ValueError, sqlite3.Error, RuntimeError, ImportError):
        return {**empty, "status": "unavailable", "errors": ["owner experiences unavailable"]}
    finally:
        if connection is not None:
            connection.close()
