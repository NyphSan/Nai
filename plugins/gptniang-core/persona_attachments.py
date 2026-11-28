"""Owner-only attachment management through the existing fixed-scope manager."""

from __future__ import annotations

import re
from pathlib import Path
from datetime import datetime
from typing import Any

from persona_daily_experiences import _desktop_constants, _resolve_binding


ARTIFACT_ID_RE = re.compile(r"^[a-f0-9]{40}$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,80}$")
CODE_RE = re.compile(r"^[A-Z0-9_]{1,80}$")


class AttachmentRefused(ValueError):
    def __init__(self, code: str, status: int):
        super().__init__(code)
        self.status = status


def _bridge(project: Path, root: Path):
    from bridge import CompanionBridge
    return CompanionBridge(project, root, surface="owner")


def _invoke(command: str, args: list[str]) -> dict[str, Any]:
    desktop = _desktop_constants()
    root, _scopes = _resolve_binding()
    project = desktop.PROJECT_ROOT
    manager = str(project / "tools/companion-runtime/companion_manage.mjs")
    bridge = _bridge(project, root)
    result = bridge._run_json_command([manager, command, "--root", str(root), *args], project,
                                     refusal_command=command)
    if result.get("command") != command:
        raise AttachmentRefused("attachment_manager_unavailable", 503)
    return result


def _safe_code(value: Any) -> str | None:
    return value if isinstance(value, str) and CODE_RE.fullmatch(value) else None


def _public_artifact(row: Any) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    message_id = row.get("sourceMessageId")
    artifact_id = row.get("artifactId")
    file_name = row.get("fileName")
    saved_at = row.get("savedAt")
    if (type(message_id) is not int or message_id == 0 or not -(2**53 - 1) <= message_id <= 2**53 - 1
            or not isinstance(artifact_id, str) or not ARTIFACT_ID_RE.fullmatch(artifact_id)):
        return None
    if not isinstance(file_name, str) or not file_name.strip() or len(file_name) > 1024:
        return None
    safe_name = re.split(r"[/\\]", file_name)[-1]
    safe_name = "".join(ch for ch in safe_name if ch >= " " and ch not in "\x7f\u202a\u202b\u202d\u202e")
    safe_name = safe_name.strip()[:255]
    if not safe_name:
        return None
    if not isinstance(saved_at, str) or len(saved_at) > 40 or not re.fullmatch(r"[0-9TtZz:+. -]+", saved_at):
        saved_at = None
    return {"sourceMessageId": message_id, "artifactId": artifact_id, "fileName": safe_name,
            "savedAt": saved_at}


def list_owner_attachments(name: str = "") -> dict[str, Any]:
    if not isinstance(name, str) or len(name) > 120 or "\x00" in name:
        raise AttachmentRefused("invalid_request", 400)
    args = ["--name", name] if name.strip() else []
    result = _invoke("private-attachments", args)
    status = result.get("status")
    if status == "ok":
        rows = result.get("artifacts")
        if not isinstance(rows, list):
            raise AttachmentRefused("attachment_result_invalid", 503)
        artifacts = [item for item in (_public_artifact(row) for row in rows[:20]) if item is not None]
        return {"status": "ok", "artifacts": artifacts}
    return {"status": status if status in {"unavailable", "failed", "refused"} else "failed",
            "code": _safe_code(result.get("code")) or "ATTACHMENT_LOOKUP_FAILED", "artifacts": []}


def stop_owner_attachment(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != {"sourceMessageId", "artifactId", "requestId"}:
        raise AttachmentRefused("invalid_request", 400)
    message_id = payload["sourceMessageId"]
    artifact_id = payload["artifactId"]
    request_id = payload["requestId"]
    if (type(message_id) is not int or message_id == 0 or not -(2**53 - 1) <= message_id <= 2**53 - 1
            or not isinstance(artifact_id, str) or not ARTIFACT_ID_RE.fullmatch(artifact_id)
            or not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id)):
        raise AttachmentRefused("invalid_request", 400)
    result = _invoke("private-attachment-stop", ["--source-message-id", str(message_id),
        "--artifact-id", artifact_id, "--request-id", request_id])
    status = result.get("status")
    if status == "stopped":
        if (result.get("sourceMessageId") != message_id or result.get("artifactId") != artifact_id
                or result.get("originalRetained") is not True
                or result.get("entryScope") != "owner_primary_private"
                or not isinstance(result.get("stoppedAt"), str) or len(result["stoppedAt"]) > 40):
            raise AttachmentRefused("attachment_stop_result_invalid", 503)
        try:
            effective_at = datetime.fromisoformat(result["stoppedAt"].replace("Z", "+00:00"))
            if effective_at.tzinfo is None:
                raise ValueError("timestamp_timezone_missing")
        except ValueError as exc:
            raise AttachmentRefused("attachment_stop_result_invalid", 503) from exc
        return {"status": "stopped", "sourceMessageId": message_id,
                "artifactId": artifact_id, "idempotent": result.get("idempotent") is True,
                "originalRetained": True, "stoppedAt": result["stoppedAt"],
                "entryScope": "owner_primary_private"}
    return {"status": status if status in {"unavailable", "failed", "refused"} else "failed",
            "code": _safe_code(result.get("code")) or "ATTACHMENT_STOP_FAILED"}
