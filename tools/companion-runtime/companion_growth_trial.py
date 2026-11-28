"""Scope-bound trial state for owner-authored persona feedback."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

import companion_growth_feedback as feedback
import companion_growth_store as growth


_TRIALS = "companion_owner_feedback_trials"
_ASSEMBLIES = "companion_owner_feedback_trial_assemblies"
_STATUSES = {"trial", "paused", "withdrawn"}
_RUN_ID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
MAX_GUIDANCE_CHARS = 1000


def _ensure_schema(connection: sqlite3.Connection) -> None:
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {_TRIALS} (
        scope_key TEXT NOT NULL, feedback_id TEXT NOT NULL, feedback_revision INTEGER NOT NULL,
        status TEXT NOT NULL, state_revision INTEGER NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY(scope_key, feedback_id))""")
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {_ASSEMBLIES} (
        scope_key TEXT NOT NULL, run_id TEXT NOT NULL, feedback_id TEXT NOT NULL,
        feedback_revision INTEGER NOT NULL, assembly_status TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(scope_key, run_id, feedback_id))""")


def _open(root: str | Path, scope: dict[str, Any]) -> tuple[sqlite3.Connection, str]:
    scope_key, _ = growth.normalize_scope(scope)
    connection = growth.open_growth_store(root)
    _ensure_schema(connection)
    return connection, scope_key


def list_trials(project_root: str | Path, scope: dict[str, Any]) -> list[dict[str, Any]]:
    """Return feedback and its trial state for one normalized conversation scope."""
    rows = feedback.list_feedback(project_root, scope)
    if not rows:
        return []
    scope_key, _ = growth.normalize_scope(scope)
    root = Path(project_root).resolve(strict=True)
    catalog = growth._catalog_module()
    path = catalog._database_path(root, create=False)
    if path.is_symlink() or not path.is_file():
        states = {}
    else:
        connection = catalog._connect_readonly(path)
        try:
            present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            states = ({row[0]: row[1:] for row in connection.execute(
                f"SELECT feedback_id,feedback_revision,status,state_revision,updated_at FROM {_TRIALS} WHERE scope_key=?",
                (scope_key,))} if _TRIALS in present else {})
        finally:
            connection.close()
    result = []
    for row in rows:
        state = states.get(row["feedback_id"])
        state_revision = state[2] if state else 0
        status = state[1] if state else "not_trialed"
        result.append({**row, "trial_status": status, "status": status, "state_revision": state_revision,
                       "trial_revision": state[0] if state else None,
                       "feedback_revision": row["revision"],
                       "stale": bool(state and state[0] != row["revision"]),
                       "trial_updated_at": state[3] if state else None})
    return result


def set_trial(project_root: str | Path, scope: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Set trial, pause, or withdrawal state with revision checks."""
    required = {"feedback_id", "revision", "state_revision", "status"}
    if not isinstance(payload, dict) or set(payload) != required:
        raise growth.GrowthStoreError("trial_payload_invalid")
    feedback_id = payload["feedback_id"]
    revision, expected = payload["revision"], payload["state_revision"]
    status = payload["status"]
    if (not isinstance(feedback_id, str) or not re.fullmatch(r"[0-9a-f]{32}", feedback_id)
            or not isinstance(revision, int) or isinstance(revision, bool) or revision < 1
            or not isinstance(expected, int) or isinstance(expected, bool) or expected < 0
            or not isinstance(status, str) or status not in _STATUSES):
        raise growth.GrowthStoreError("trial_payload_invalid")
    connection, scope_key = _open(project_root, scope)
    try:
        connection.execute("BEGIN IMMEDIATE")
        current = next((row for row in feedback.list_feedback(project_root, scope)
                        if row["feedback_id"] == feedback_id), None)
        if current is None:
            raise growth.GrowthStoreError("feedback_revision_conflict")
        row = connection.execute(f"SELECT state_revision FROM {_TRIALS} WHERE scope_key=? AND feedback_id=?",
                                 (scope_key, feedback_id)).fetchone()
        actual = row[0] if row else 0
        if actual != expected:
            raise growth.GrowthStoreError("trial_revision_conflict")
        if status == "trial" and current["revision"] != revision:
            raise growth.GrowthStoreError("feedback_revision_conflict")
        if status != "trial" and row:
            bound = connection.execute(f"SELECT feedback_revision FROM {_TRIALS} WHERE scope_key=? AND feedback_id=?",
                                       (scope_key, feedback_id)).fetchone()[0]
            if bound != revision:
                raise growth.GrowthStoreError("feedback_revision_conflict")
        elif status != "trial" and current["revision"] != revision:
            raise growth.GrowthStoreError("feedback_revision_conflict")
        next_revision = actual + 1
        stamp = growth._stamp()
        connection.execute(f"""INSERT INTO {_TRIALS}
            (scope_key,feedback_id,feedback_revision,status,state_revision,updated_at) VALUES(?,?,?,?,?,?)
            ON CONFLICT(scope_key,feedback_id) DO UPDATE SET feedback_revision=excluded.feedback_revision,
            status=excluded.status,state_revision=excluded.state_revision,updated_at=excluded.updated_at""",
            (scope_key, feedback_id, revision, status, next_revision, stamp))
        connection.execute("COMMIT")
        return {"feedback_id": feedback_id, "revision": revision, "status": status,
                "state_revision": next_revision, "updated_at": stamp}
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


def build_trial_guidance(project_root: str | Path, scope: dict[str, Any]) -> dict[str, Any]:
    """Build an explicitly labeled, scope-local candidate block; the model judges relevance."""
    active = [row for row in list_trials(project_root, scope)
              if row["trial_status"] == "trial" and not row["stale"]]
    parts = []
    refs = []
    used = 0
    for row in active:
        item = (f"- 类别：{row['category']}；指导：{row['guidance']}；适用对象：{row['target']}；"
                f"场景：{row['scene']}；例外：{row['exceptions']}。")
        if used + len(item) > MAX_GUIDANCE_CHARS:
            refs.append({"feedback_id": row["feedback_id"], "revision": row["revision"],
                         "assembly_status": "omitted_by_budget"})
            continue
        parts.append(item)
        refs.append({"feedback_id": row["feedback_id"], "revision": row["revision"],
                     "assembly_status": "candidate"})
        used += len(item)
    if not parts:
        return {"guidance": "", "refs": refs}
    guidance = ("[主人反馈试用候选：仅为待验证的行为指导，不替代原角色依据或固定表达路径。"
                "请结合当前消息和提供的同范围上下文判断适用对象、场景及例外；例外优先。"
                "相关时自然体现，不相关时忽略，不复述这些规则，不声称已形成稳定习惯。]\n"
                + "\n".join(parts))
    return {"guidance": guidance, "refs": refs}


def record_trial_assembly(project_root: str | Path, scope: dict[str, Any], run_id: str,
                          refs: list[dict[str, Any]], assembly_status: str) -> None:
    """Persist only feedback/version references and actual assembly result, never message text."""
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise growth.GrowthStoreError("run_id_invalid")
    if assembly_status not in {"assembled", "omitted_by_budget"} or not isinstance(refs, list):
        raise growth.GrowthStoreError("assembly_receipt_invalid")
    connection, scope_key = _open(project_root, scope)
    try:
        connection.execute("BEGIN IMMEDIATE")
        stamp = growth._stamp()
        for ref in refs:
            if (not isinstance(ref, dict) or not {"feedback_id", "revision"}.issubset(ref)
                    or not isinstance(ref["feedback_id"], str)
                    or not re.fullmatch(r"[0-9a-f]{32}", ref["feedback_id"])
                    or not isinstance(ref["revision"], int) or isinstance(ref["revision"], bool)):
                raise growth.GrowthStoreError("assembly_receipt_invalid")
            status = ref.get("assembly_status", assembly_status)
            if not isinstance(status, str) or status not in {"assembled", "omitted_by_budget"}:
                raise growth.GrowthStoreError("assembly_receipt_invalid")
            connection.execute(f"""INSERT OR REPLACE INTO {_ASSEMBLIES}
                (scope_key,run_id,feedback_id,feedback_revision,assembly_status,created_at)
                VALUES(?,?,?,?,?,?)""", (scope_key, run_id, ref["feedback_id"], ref["revision"], status, stamp))
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


def list_trial_assemblies(project_root: str | Path, scope: dict[str, Any], feedback_id: str) -> list[dict[str, Any]]:
    if not isinstance(feedback_id, str) or not re.fullmatch(r"[0-9a-f]{32}", feedback_id):
        raise growth.GrowthStoreError("feedback_id_invalid")
    try:
        scope_key, _ = growth.normalize_scope(scope)
        root = Path(project_root).resolve(strict=True)
        catalog = growth._catalog_module()
        path = catalog._database_path(root, create=False)
        if path.is_symlink() or not path.is_file():
            return []
        connection = catalog._connect_readonly(path)
    except growth.GrowthStoreError as error:
        if str(error) == "catalog_unavailable":
            return []
        raise
    try:
        present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if _ASSEMBLIES not in present:
            return []
        return [{"run_id": row[0], "revision": row[1], "assembly_status": row[2], "status": row[2], "created_at": row[3]}
                for row in connection.execute(f"""SELECT run_id,feedback_revision,assembly_status,created_at
                    FROM {_ASSEMBLIES} WHERE scope_key=? AND feedback_id=? ORDER BY created_at,run_id""",
                    (scope_key, feedback_id))]
    finally:
        connection.close()
