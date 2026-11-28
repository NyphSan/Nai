"""Versioned owner guidance stored in the existing companion catalog."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Callable

import companion_growth_store as growth


_FEEDBACK_ID = re.compile(r"[0-9a-f]{32}\Z")
_CATEGORIES = {"timing", "expression", "positive"}
_FIELDS = {"feedback_id", "revision", "category", "guidance", "target", "scene", "exceptions", "source"}
_TEXT_LIMITS = {"guidance": 800, "target": 120, "scene": 400, "exceptions": 400}
_TABLE = "companion_owner_feedback"
_HISTORY = "companion_owner_feedback_revisions"


def _validated_payload(payload: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    if not isinstance(payload, dict) or set(payload) != _FIELDS:
        raise growth.GrowthStoreError("feedback_payload_invalid")
    feedback_id = payload["feedback_id"]
    if not isinstance(feedback_id, str) or not _FEEDBACK_ID.fullmatch(feedback_id):
        raise growth.GrowthStoreError("feedback_id_invalid")
    revision = payload["revision"]
    if type(revision) is not int or revision < 0:
        raise growth.GrowthStoreError("revision_invalid")
    category = payload["category"]
    if not isinstance(category, str) or category not in _CATEGORIES:
        raise growth.GrowthStoreError("category_invalid")
    normalized: dict[str, Any] = {"feedback_id": feedback_id, "revision": revision, "category": category}
    for field, limit in _TEXT_LIMITS.items():
        value = payload[field]
        if not isinstance(value, str) or len(value) > limit or (field == "guidance" and not value.strip()):
            raise growth.GrowthStoreError(f"{field}_invalid")
        normalized[field] = value.strip()
    source = payload["source"]
    run_id: str | None = None
    if source is not None:
        if not isinstance(source, dict) or set(source) != {"run_id"} or not isinstance(source["run_id"], str):
            raise growth.GrowthStoreError("source_invalid")
        try:
            run_id = str(uuid.UUID(source["run_id"]))
        except (ValueError, AttributeError) as exc:
            raise growth.GrowthStoreError("source_invalid") from exc
    normalized["source"] = {"run_id": run_id} if run_id is not None else None
    return normalized, run_id


def _ensure_schema(connection: sqlite3.Connection) -> None:
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {_TABLE}(
        scope_key TEXT NOT NULL, feedback_id TEXT NOT NULL, revision INTEGER NOT NULL,
        payload_json TEXT NOT NULL, source_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY(scope_key, feedback_id))""")
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {_HISTORY}(
        scope_key TEXT NOT NULL, feedback_id TEXT NOT NULL, revision INTEGER NOT NULL,
        payload_json TEXT NOT NULL, source_json TEXT, created_at TEXT NOT NULL,
        PRIMARY KEY(scope_key, feedback_id, revision))""")


def _decode(revision: int, payload_json: str, source_json: str | None,
            created_at: str, updated_at: str) -> dict[str, Any]:
    item = json.loads(payload_json)
    item.update({"revision": revision, "source": json.loads(source_json) if source_json is not None else None,
                 "created_at": created_at, "updated_at": updated_at})
    return item


def _open_for_write(project_root: str | Path, thread_id: str) -> sqlite3.Connection:
    try:
        return growth.open_growth_store(project_root)
    except growth.GrowthStoreError as exc:
        if str(exc) != "catalog_unavailable":
            raise
        root = Path(project_root).resolve(strict=True)
        catalog = growth._catalog_module()
        path = catalog._database_path(root, create=False)
        if path.is_symlink() or path.exists():
            raise
        catalog.initialize_catalog(root, thread_id, [], allowed_root=root)
        return growth.open_growth_store(root)


def list_feedback(project_root: str | Path, scope: dict[str, Any]) -> list[dict[str, Any]]:
    """Read feedback for one normalized scope; an unavailable catalog is empty."""
    scope_key, _ = growth.normalize_scope(scope)
    root = Path(project_root).resolve(strict=True)
    catalog = growth._catalog_module()
    path = catalog._database_path(root, create=False)
    if path.is_symlink() or not path.is_file():
        return []
    connection = catalog._connect_readonly(path)
    try:
        present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if _TABLE not in present:
            return []
        rows = connection.execute(f"""SELECT revision,payload_json,source_json,created_at,updated_at
            FROM {_TABLE} WHERE scope_key=? ORDER BY created_at,feedback_id""", (scope_key,)).fetchall()
        return [_decode(*row) for row in rows]
    finally:
        connection.close()


def save_feedback(
    project_root: str | Path,
    scope: dict[str, Any],
    payload: dict[str, Any],
    source_validator: Callable[[dict[str, str]], dict[str, Any]] | None,
) -> dict[str, Any]:
    """Create or compare-and-swap owner guidance, keeping every version in catalog SQLite."""
    scope_key, _ = growth.normalize_scope(scope)
    normalized, run_id = _validated_payload(payload)
    source_metadata: dict[str, Any] | None = None
    if run_id is not None:
        if not callable(source_validator):
            raise growth.GrowthStoreError("source_validator_required")
        try:
            validated = source_validator({"run_id": run_id})
        except growth.GrowthStoreError:
            raise
        except Exception as exc:
            raise growth.GrowthStoreError("source_invalid") from exc
        if not isinstance(validated, dict):
            raise growth.GrowthStoreError("source_invalid")
        try:
            source_metadata = json.loads(json.dumps(validated, ensure_ascii=False, sort_keys=True))
        except (TypeError, ValueError) as exc:
            raise growth.GrowthStoreError("source_invalid") from exc
    source_value = ({"run_id": run_id, "metadata": source_metadata} if run_id is not None else None)
    user_fields = {key: value for key, value in normalized.items() if key not in {"revision", "source"}}
    user_fields["source"] = normalized["source"]
    payload_json = json.dumps(user_fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    source_json = (json.dumps(source_value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                   if source_value is not None else None)
    stamp = growth._stamp()
    connection = _open_for_write(project_root, scope["sessionId"])
    try:
        connection.execute("BEGIN IMMEDIATE")
        _ensure_schema(connection)
        row = connection.execute(f"""SELECT revision,payload_json,source_json,created_at,updated_at
            FROM {_TABLE} WHERE scope_key=? AND feedback_id=?""",
                                 (scope_key, normalized["feedback_id"])).fetchone()
        if row is None:
            if normalized["revision"] != 0:
                raise growth.GrowthStoreError("revision_conflict")
            revision = 1
            connection.execute(f"""INSERT INTO {_TABLE}
                (scope_key,feedback_id,revision,payload_json,source_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?)""",
                (scope_key, normalized["feedback_id"], revision, payload_json, source_json, stamp, stamp))
        else:
            current_revision, current_json, current_source, created_at, updated_at = row
            if current_json == payload_json:
                connection.execute("COMMIT")
                return _decode(current_revision, current_json, current_source, created_at, updated_at)
            if normalized["revision"] != current_revision:
                raise growth.GrowthStoreError("revision_conflict")
            previous = json.loads(current_json).get("source")
            if (previous or {}).get("run_id") != run_id:
                raise growth.GrowthStoreError("source_conflict")
            # Keep the first trusted source metadata bound to this feedback ID.
            source_json = current_source
            revision = current_revision + 1
            connection.execute(f"""UPDATE {_TABLE} SET revision=?,payload_json=?,source_json=?,updated_at=?
                WHERE scope_key=? AND feedback_id=?""",
                (revision, payload_json, source_json, stamp, scope_key, normalized["feedback_id"]))
        connection.execute(f"""INSERT INTO {_HISTORY}
            (scope_key,feedback_id,revision,payload_json,source_json,created_at) VALUES(?,?,?,?,?,?)""",
            (scope_key, normalized["feedback_id"], revision, payload_json, source_json, stamp))
        current = connection.execute(f"""SELECT revision,payload_json,source_json,created_at,updated_at FROM {_TABLE}
            WHERE scope_key=? AND feedback_id=?""", (scope_key, normalized["feedback_id"])).fetchone()
        connection.execute("COMMIT")
        return _decode(*current)
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
