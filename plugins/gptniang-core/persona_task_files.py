"""Read-only, scope-bound access to images produced by companion deferred tasks."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
from io import BytesIO
import re
import sqlite3
import subprocess
from urllib.parse import quote

MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_PREVIEW_BYTES = 3 * 1024 * 1024
MAX_PIXELS = 16_000_000
PROJECT = Path(__file__).resolve().parents[2]
PREVIEW_PYTHON = Path(r"C:/Users/LocalUser/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe")
PREVIEW_SCRIPT = PROJECT / "tools/companion-runtime/companion_task_preview_image.py"
HASH_RE = re.compile(r"^[a-f0-9]{64}$")
TASK_RE = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")

class TaskFileError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code

def _fail(code): raise TaskFileError(code)

def _scope(scope):
    if not isinstance(scope, dict): _fail("scope_invalid")
    v = {"session_id": scope.get("sessionId", scope.get("session_id")),
         "conversation_kind": scope.get("kind", scope.get("conversation_kind")),
         "conversation_id": scope.get("conversationId", scope.get("conversation_id", scope.get("privateId", scope.get("groupId")))),
         "bot_id": scope.get("botId", scope.get("bot_id"))}
    if v["conversation_kind"] not in ("private", "group") or any(not isinstance(v[k], (str, int)) or not str(v[k]).strip()
        for k in ("session_id", "conversation_id", "bot_id")): _fail("scope_invalid")
    v = {k: str(x) for k, x in v.items()}
    if any(len(v[k]) > 200 or any(ord(c) < 32 for c in v[k]) for k in ("session_id", "conversation_id", "bot_id")):
        _fail("scope_invalid")
    return v

def _open(path):
    p = Path(path)
    try:
        if p.is_symlink() or not p.is_file(): _fail("database_unavailable")
        p = p.resolve(strict=True)
        uri = "file:" + quote(str(p).replace("\\", "/"), safe="/:_") + "?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=3)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        return db, p.parent
    except TaskFileError: raise
    except (OSError, RuntimeError, sqlite3.Error): _fail("database_unavailable")

def _cols(db): return {r["name"] for r in db.execute("PRAGMA table_info(deferred_tasks)")}

def _row(db, task_id, scope):
    if not isinstance(task_id, str) or not TASK_RE.fullmatch(task_id): _fail("task_id_invalid")
    cols = _cols(db)
    if not {"task_id", "session_id", "bot_id", "status", "created_at", "input_json", "result_id", "result_hash", "result_json"}.issubset(cols):
        _fail("database_schema_unavailable")
    kind = "conversation_kind" if "conversation_kind" in cols else "'group' AS conversation_kind"
    cid = "conversation_id" if "conversation_id" in cols else "group_id AS conversation_id"
    row = db.execute(f"SELECT *,{kind},{cid} FROM deferred_tasks WHERE task_id=?", (task_id,)).fetchone()
    if row is None: return None
    expected = _scope(scope)
    return row if (str(row["session_id"]) == expected["session_id"] and str(row["bot_id"]) == expected["bot_id"]
        and row["conversation_kind"] == expected["conversation_kind"] and str(row["conversation_id"]) == expected["conversation_id"]) else None

def _artifact(root, descriptor):
    raw = descriptor.get("path")
    if not isinstance(raw, str) or not raw or "\\" in raw or "\x00" in raw: _fail("artifact_path_invalid")
    rel = PurePosixPath(raw)
    if rel.is_absolute() or any(p in ("", ".", "..") for p in rel.parts): _fail("artifact_path_invalid")
    current = root
    try:
        for part in rel.parts:
            current = current / part
            if current.is_symlink(): _fail("artifact_path_invalid")
            current.lstat()
        if not current.is_file(): _fail("artifact_invalid")
        resolved = current.resolve(strict=True)
        resolved.relative_to(root.resolve(strict=True))
        return resolved
    except TaskFileError: raise
    except FileNotFoundError: _fail("artifact_missing")
    except (OSError, RuntimeError, ValueError): _fail("artifact_unavailable")

def _make_preview(data, media):
    try:
        from PIL import Image, ImageOps
        image_input = BytesIO(data)
        with Image.open(image_input) as source:
            if source.format not in {"PNG", "JPEG"} or source.width * source.height > MAX_PIXELS:
                _fail("image_decode_failed")
            source.load()
            image = ImageOps.exif_transpose(source).convert("RGBA")
        image.thumbnail((1600, 1600))
        output = BytesIO()
        image.save(output, "PNG")
        preview = output.getvalue()
        preview_media = "image/png"
        if len(preview) > MAX_PREVIEW_BYTES:
            background = Image.new("RGB", image.size, "white")
            background.paste(image, mask=image.getchannel("A"))
            output = BytesIO(); background.save(output, "JPEG", quality=84)
            preview = output.getvalue(); preview_media = "image/jpeg"
    except ImportError:
        try:
            run = subprocess.run([str(PREVIEW_PYTHON), "-B", str(PREVIEW_SCRIPT)], input=data,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=False)
        except (OSError, subprocess.TimeoutExpired): _fail("image_decode_failed")
        preview = run.stdout
        if run.returncode != 0: _fail("image_decode_failed")
        preview_media = "image/png" if preview.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg"
    except TaskFileError: raise
    except Exception: _fail("image_decode_failed")
    if not preview or len(preview) > MAX_PREVIEW_BYTES: _fail("image_decode_failed")
    if preview.startswith(b"\x89PNG\r\n\x1a\n"): preview_media = "image/png"
    elif preview.startswith(b"\xff\xd8\xff"): preview_media = "image/jpeg"
    else: _fail("preview_signature_invalid")
    return preview, preview_media

def _verified(row, root):
    if not row["result_id"] or not row["result_hash"] or not row["result_json"]: return {"asset_status": "not_completed"}
    try: obj = json.loads(row["result_json"])
    except (TypeError, json.JSONDecodeError): return {"asset_status": "corrupt"}
    if not isinstance(obj, dict) or obj.get("kind") != "file": return {"asset_status": "no_image"}
    expected = re.fullmatch(r"image-artifacts/" + re.escape(str(row["task_id"])) + r"/artifact\.(?:png|jpg|jpeg)", str(obj.get("path", "")))
    if not expected: return {"asset_status": "corrupt", "code": "artifact_path_invalid"}
    try:
        if obj.get("sha256") is not None and not HASH_RE.fullmatch(str(obj["sha256"])): _fail("result_hash_invalid")
        path = _artifact(root, obj)
        size = path.stat().st_size
        if size <= 0 or size > MAX_IMAGE_BYTES: _fail("artifact_size_invalid")
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if len(data) != size: _fail("artifact_read_inconsistent")
        if obj.get("bytes") is not None and obj["bytes"] != size: _fail("artifact_size_mismatch")
        if obj.get("sha256") is not None and obj["sha256"] != digest: _fail("result_hash_mismatch")
        if row["result_hash"] != digest: _fail("result_hash_mismatch")
        media = obj.get("mediaType")
        signatures = {"image/png": data.startswith(b"\x89PNG\r\n\x1a\n"), "image/jpeg": data.startswith(b"\xff\xd8\xff"),
                      "image/webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP"}
        if media not in signatures or not signatures[media]: _fail("media_signature_invalid")
        preview, preview_media = _make_preview(data, media)
        return {"asset_status": "ready", "sha256": digest, "bytes": size, "media_type": media,
                "preview_sha256": hashlib.sha256(preview).hexdigest(), "preview_bytes": len(preview),
                "preview_media_type": preview_media, "extension": Path(obj["path"]).suffix.lstrip(".").lower(),
                "_data": data, "_preview": preview}
    except TaskFileError as exc:
        return {"asset_status": "missing" if exc.code == "artifact_missing" else "corrupt", "code": exc.code}

def _list_asset_metadata(row, root):
    """Cheap list check: metadata, path ownership, existence and stat only."""
    if not row["result_id"] or not row["result_hash"] or not row["result_json"]:
        return {"asset_status": "not_completed"}
    try: obj = json.loads(row["result_json"])
    except (TypeError, json.JSONDecodeError): return {"asset_status": "corrupt_metadata"}
    if not isinstance(obj, dict): return {"asset_status": "corrupt_metadata"}
    if obj.get("kind") != "file": return {"asset_status": "no_image"}
    expected = re.fullmatch(r"image-artifacts/" + re.escape(str(row["task_id"])) + r"/artifact\.(?:png|jpg|jpeg)", str(obj.get("path", "")))
    if not expected: return {"asset_status": "corrupt_metadata"}
    digest = obj.get("sha256")
    if not isinstance(digest, str) or not HASH_RE.fullmatch(digest) or row["result_hash"] != digest:
        return {"asset_status": "corrupt_metadata"}
    declared_size = obj.get("bytes")
    media = obj.get("mediaType")
    extension = Path(obj["path"]).suffix.lstrip(".").lower()
    expected_media = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg"}.get(extension)
    if (not isinstance(declared_size, int) or isinstance(declared_size, bool) or declared_size <= 0
        or declared_size > MAX_IMAGE_BYTES or media != expected_media):
        return {"asset_status": "corrupt_metadata"}
    try:
        path = _artifact(root, obj)
        size = path.stat().st_size
        if size <= 0 or size > MAX_IMAGE_BYTES or declared_size != size:
            return {"asset_status": "corrupt_metadata"}
    except TaskFileError as exc:
        if exc.code == "artifact_missing": return {"asset_status": "missing"}
        return {"asset_status": "corrupt_metadata"}
    return {"asset_status": "not_verified", "sha256": digest, "bytes": size,
        "media_type": media, "extension": extension, "hash_status": "not_verified"}

def _metadata(row, root):
    try: inp = json.loads(row["input_json"] or "{}")
    except (TypeError, json.JSONDecodeError): inp = {}
    if not isinstance(inp, dict) or inp.get("capability") not in (None, "drawing"): return None
    v = _list_asset_metadata(row, root)
    item = {"task_id": row["task_id"], "result_id": row["result_id"], "status": row["status"],
        "receipt_state": row["receipt_state"] if "receipt_state" in row.keys() else None,
        "created_at": row["created_at"], **v}
    for source, target in (("sourceTaskRef", "source_task_ref"), ("sourceSenderId", "source_sender_id"),
        ("sourceMessageId", "source_message_id"), ("parentTaskId", "parent_task_id"),
        ("drawingIntent", "drawing_intent")):
        val = inp.get(source)
        if isinstance(val, (str, int)) and str(val).strip() and len(str(val)) <= 200: item[target] = str(val)
    summary = inp.get("requestSummary", inp.get("request_summary", inp.get("request")))
    if isinstance(summary, str) and summary.strip() and not any(ord(c) < 32 for c in summary):
        item["request_summary"] = summary.strip()[:240]
    return item

def list_task_files(db_path, *, scope, limit=50):
    """Return scoped drawing-task metadata without prompt text or local paths."""
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100: _fail("limit_invalid")
    s = _scope(scope)
    db, root = _open(db_path)
    try:
        cols = _cols(db)
        if not {"session_id", "bot_id", "status", "created_at"}.issubset(cols): _fail("database_schema_unavailable")
        kind = "conversation_kind" if "conversation_kind" in cols else "'group'"
        cid = "conversation_id" if "conversation_id" in cols else "group_id"
        rows = db.execute(f"SELECT * FROM deferred_tasks WHERE session_id=? AND bot_id=? AND {kind}=? AND {cid}=? ORDER BY created_at DESC,task_id DESC LIMIT ?",
            (s["session_id"], s["bot_id"], s["conversation_kind"], s["conversation_id"], limit)).fetchall()
        return {"status": "ok", "scope_kind": s["conversation_kind"], "items": [v for r in rows if (v := _metadata(r, root)) is not None]}
    except sqlite3.Error: _fail("database_read_failed")
    finally: db.close()

def read_task_file(db_path, task_id, *, scope, variant="original"):
    """Return hash-verified original bytes by stable task ID; no path is accepted or returned."""
    if variant not in ("original", "preview"): _fail("variant_invalid")
    db, root = _open(db_path)
    try:
        row = _row(db, task_id, scope)
        if row is None: return {"status": "not_found", "task_id": task_id}
        try: input_data = json.loads(row["input_json"] or "{}")
        except (TypeError, json.JSONDecodeError): return {"status": "not_found", "task_id": task_id}
        if not isinstance(input_data, dict) or input_data.get("capability") != "drawing":
            return {"status": "not_found", "task_id": task_id}
        v = _verified(row, root)
        base = {"task_id": task_id, "result_id": row["result_id"], "task_status": row["status"],
            "receipt_state": row["receipt_state"] if "receipt_state" in row.keys() else None}
        if v["asset_status"] != "ready": return {"status": v["asset_status"], **base, **({"code": v["code"]} if "code" in v else {})}
        data = v["_data"] if variant == "original" else v["_preview"]
        media = v["media_type"] if variant == "original" else v["preview_media_type"]
        data_hash = v["sha256"] if variant == "original" else v["preview_sha256"]
        return {"status": "ok", **base, "sha256": data_hash, "bytes": len(data),
            "source_sha256": v["sha256"], "source_bytes": v["bytes"], "media_type": media,
            "variant": variant, "data": data, "extension": v["extension"]}
    except sqlite3.Error: _fail("database_read_failed")
    finally: db.close()
