"""Resolve an exact, previously delivered drawing as native vision input."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

from companion_media_input import (
    MAX_TASK_RESULT_IMAGE_BYTES,
    _image_format,
    _relative_path,
    _safe_components,
)


SCHEMA = "companion-own-image-binding-v1"
MAX_MANIFEST_BYTES = 8192
_TASK_ID = re.compile(r"^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$")
_HASH = re.compile(r"^[a-f0-9]{64}$")
_ARTIFACT = re.compile(r"^image-artifacts/([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})/artifact\.(?:png|jpg|jpeg)$")


def _failed(code: str) -> dict:
    return {"context_text": "", "inputs": [], "statuses": [{"kind": "image", "status": "failed", "code": code}]}


def _safe_manifest(root: Path, relative: str) -> dict:
    rel = _relative_path(relative)
    if rel is None or len(rel.parts) != 3 or rel.parts[:2] != ("staging", "own-image-input") or not rel.name.endswith(".json"):
        raise ValueError("own_image_manifest_path_invalid")
    path = root.joinpath(*rel.parts)
    if (not _safe_components(root, path) or not path.is_file() or path.stat().st_size > MAX_MANIFEST_BYTES):
        raise ValueError("own_image_manifest_unavailable")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("own_image_manifest_invalid")
    return value


def _ledger_path(root: Path, session_id: str) -> Path:
    # This feature intentionally accepts only the master's private worker ledger.
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("own_image_scope_invalid")
    state = root / "qq-worker-state"
    ledger = state / "deferred-tasks.sqlite"
    if not _safe_components(root, state) or not _safe_components(root, ledger) or not ledger.is_file():
        raise ValueError("own_image_task_unavailable")
    return ledger


def _decode_image(path: Path) -> bool:
    try:
        from PIL import Image
        with Image.open(path) as image:
            image.verify()
        return True
    except Exception:
        return False


def load_own_image_input(root, session_id, relative, *, kind, conversation_id, bot_id) -> dict:
    """Resolve a server-staged task binding to a validated native ``localImage``.

    The manifest never supplies a filesystem path. The only artifact path is read
    from the exact deferred task row and must match that task's fixed artifact layout.
    """
    try:
        base = Path(root).absolute()
        if base.resolve(strict=True) != base or not _safe_components(Path(base.anchor), base):
            return _failed("own_image_root_invalid")
        manifest = _safe_manifest(base, relative)
        expected_scope = {"sessionId": session_id, "kind": kind,
                          "conversationId": conversation_id, "botId": bot_id}
        if (set(manifest) != {"schema", "scope", "taskId", "resultHash"}
                or manifest.get("schema") != SCHEMA or manifest.get("scope") != expected_scope
                or kind != "private" or not _TASK_ID.fullmatch(str(manifest.get("taskId", "")))
                or not _HASH.fullmatch(str(manifest.get("resultHash", "")))):
            return _failed("own_image_binding_invalid")

        task_id, expected_hash = manifest["taskId"], manifest["resultHash"]
        ledger = _ledger_path(base, session_id)
        with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            row = db.execute(
                "SELECT task_id,session_id,conversation_kind,conversation_id,bot_id,input_json,result_json,result_hash,status,"
                "consumption_state,receipt_state,receipt_id,delivery_send_state,delivery_send_receipt "
                "FROM deferred_tasks WHERE task_id=? AND session_id=? AND conversation_kind='private' "
                "AND conversation_id=? AND bot_id=? AND length(input_json)<=8192 AND length(result_json)<=8192",
                (task_id, session_id, conversation_id, bot_id),
            ).fetchone()
        if not row:
            return _failed("own_image_task_unavailable")
        (row_task, row_session, row_kind, row_conversation, row_bot, input_json, result_json,
         row_hash, status, consumption_state, receipt_state, receipt_id, send_state, send_receipt) = row
        if (row_task != task_id or row_session != session_id or row_kind != kind
                or row_conversation != conversation_id or row_bot != bot_id):
            return _failed("own_image_scope_mismatch")
        try:
            task_input, result = json.loads(input_json), json.loads(result_json)
        except (TypeError, ValueError):
            return _failed("own_image_task_invalid")
        if (not isinstance(task_input, dict) or task_input.get("capability") != "drawing"
                or str(task_input.get("sourceSenderId", "")) != conversation_id):
            return _failed("own_image_not_owner_drawing")
        if (status != "ready" or consumption_state != "consumed" or receipt_state != "SUCCEEDED"
                or not isinstance(receipt_id, str) or not receipt_id.strip()):
            return _failed("own_image_not_sent")
        # Current send receipts carry both accepted state and receipt; older durable
        # successful receipts retain receipt_id even if the send-state column is null.
        if send_state not in (None, "accepted") or (send_state == "accepted" and send_receipt != receipt_id):
            return _failed("own_image_send_evidence_invalid")
        path_match = _ARTIFACT.fullmatch(str(result.get("path", ""))) if isinstance(result, dict) else None
        size = result.get("bytes") if isinstance(result, dict) else None
        if (row_hash != expected_hash or not isinstance(result, dict) or result.get("kind") != "file"
                or path_match is None or path_match.group(1) != task_id
                or result.get("sha256") != expected_hash
                or result.get("mediaType") not in {"image/png", "image/jpeg"}
                or type(size) is not int or not 0 < size <= MAX_TASK_RESULT_IMAGE_BYTES):
            return _failed("own_image_result_invalid")
        image_path = base / "qq-worker-state" / Path(*result["path"].split("/"))
        if not _safe_components(base / "qq-worker-state", image_path) or not image_path.is_file():
            return _failed("own_image_file_unavailable")
        valid, code = _image_format(image_path, size, expected_hash, MAX_TASK_RESULT_IMAGE_BYTES)
        if not valid:
            return _failed(code)
        if not _decode_image(image_path):
            return _failed("own_image_decode_failed")
        return {"context_text": "这是奈此前在当前私聊已成功发出的原图。请直接观察图像像素，再回答当前问题；不要仅根据任务名或历史文字猜测。",
                "inputs": [{"type": "localImage", "path": str(image_path)}],
                "statuses": [{"kind": "image", "status": "ready"}],
                "taskId": task_id, "resultHash": expected_hash, "image_path": str(image_path)}
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error, json.JSONDecodeError) as exc:
        code = str(exc) if str(exc).startswith("own_image_") else "own_image_unavailable"
        return _failed(code)
