"""Read-only native Codex vision provider for companion appearance assets.

This module is intentionally independent from QQ, runtime event delivery, and
the appearance panel.  It snapshots one already-selected asset, sends the
original image bytes through Codex app-server's native ``localImage`` input,
and commits a structured short description only through the asset store's CAS
receipt API.
"""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import uuid

from companion_appearance_assets import AppearanceError, AppearanceStore


_FIELDS = (
    "hair", "hair_color", "clothing", "color_palette", "distinctive_features", "uncertain"
)
_MAX_FIELD_CHARS = 240
_BLOCKED_FEATURES = (
    "memories", "apps", "plugins", "multi_agent", "shell_tool", "unified_exec",
    "view_image", "computer_use", "in_app_browser", "browser_use",
    "browser_use_external", "context_management", "standalone_web_search",
    "tool_suggest", "deferred_executor", "multi_agent_v2", "goals", "hooks",
    "request_permissions_tool", "shell_snapshot", "skill_search", "image_generation",
)


class AppearanceVisionError(RuntimeError):
    """A safe, bounded native vision-provider failure."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def recognize_appearance(
    root: str | os.PathLike[str],
    *,
    asset_id: str,
    version: int,
    request_id: str,
    task_id: str | None = None,
    timeout_seconds: int = 180,
    codex_executable: str | os.PathLike[str] | None = None,
    model: str = "gpt-6.1-sol",
    effort: str = "high",
) -> dict[str, Any]:
    """Recognize the explicitly selected image and CAS-store the result.

    ``root`` must be an absolute caller-owned AppearanceStore root.  The
    asset/version/request tuple is validated before any provider call.  A
    stale tuple returns normally with ``accepted=False``.  Provider, decoding,
    or schema failures are recorded as ``failed`` when the same CAS token is
    still current; they never manufacture a description or erase owner text.
    """
    if type(version) is not int or version < 1:
        raise AppearanceVisionError("INPUT_INVALID")
    if (not isinstance(asset_id, str) or not asset_id.startswith("ast_")
            or not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id)
            or type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 600
            or (task_id is not None and (not isinstance(task_id, str) or not task_id.strip()
                                         or len(task_id) > 200 or any(ord(c) < 32 for c in task_id)))
            or not isinstance(model, str) or not model or len(model) > 100
            or effort not in {"low", "medium", "high", "xhigh", "max"}):
        raise AppearanceVisionError("INPUT_INVALID")

    root_path = Path(root)
    if not root_path.is_absolute() or not root_path.is_dir() or not (root_path / "state.json").is_file():
        raise AppearanceVisionError("ASSET_ROOT_INVALID")
    if root_path.is_symlink() or (root_path / "state.json").is_symlink():
        raise AppearanceVisionError("ASSET_ROOT_INVALID")
    store = AppearanceStore(root_path)
    current = store.read_current()
    recognition = current.get("recognition") or {}
    if (current.get("current_asset_id") != asset_id or current.get("version") != version
            or recognition.get("status") != "pending" or recognition.get("request_id") != request_id):
        return {"accepted": False, "status": "stale", "reason": "stale"}

    snapshot = store.read_current(include_image_bytes=True)
    asset = snapshot.get("asset") or {}
    image_bytes = snapshot.get("image_bytes")
    if (snapshot.get("current_asset_id") != asset_id or snapshot.get("version") != version
            or (snapshot.get("recognition") or {}).get("status") != "pending"
            or (snapshot.get("recognition") or {}).get("request_id") != request_id):
        return {"accepted": False, "status": "stale", "reason": "stale"}
    if not isinstance(image_bytes, bytes) or not image_bytes:
        receipt = store.apply_recognition(asset_id=asset_id, version=version, request_id=request_id,
                                          status="failed", task_id=None)
        return {"accepted": False, "status": "failed", "reason": "asset_missing", "receipt": receipt}
    image_hash = sha256(image_bytes).hexdigest()
    if image_hash != asset.get("sha256"):
        receipt = store.apply_recognition(asset_id=asset_id, version=version, request_id=request_id,
                                          status="failed", task_id=None)
        return {"accepted": False, "status": "failed", "reason": "asset_integrity_failed", "receipt": receipt}

    provider_task_id = task_id or f"vision-{uuid.uuid4().hex}"
    try:
        executable = str(codex_executable) if codex_executable else shutil.which("codex")
        if not executable:
            raise AppearanceVisionError("provider_unavailable")
        with tempfile.TemporaryDirectory(prefix="codex-appearance-vision-", ignore_cleanup_errors=True) as work_dir:
            work = Path(work_dir).resolve()
            extension = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(asset.get("mime_type"))
            if extension is None:
                raise AppearanceVisionError("asset_format_unsupported")
            image_path = work / f"{asset_id}{extension}"
            image_path.write_bytes(image_bytes)
            if sha256(image_path.read_bytes()).hexdigest() != image_hash:
                raise AppearanceVisionError("snapshot_integrity_failed")
            fields, native_id = _call_codex_vision(
                executable, image_path, cwd=work, model=model, effort=effort,
                timeout_seconds=timeout_seconds,
            )
            provider_task_id = task_id or native_id or provider_task_id
        description = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
        receipt = store.apply_recognition(
            asset_id=asset_id, version=version, request_id=request_id,
            status="recognized", description=description, task_id=provider_task_id,
        )
        if not receipt.get("accepted"):
            return {"accepted": False, "status": "stale", "reason": receipt.get("reason"),
                    "task_id": provider_task_id, "sha256": image_hash, "fields": fields}
        return {"accepted": True, "status": "recognized", "reason": None,
                "task_id": provider_task_id, "sha256": image_hash, "fields": fields,
                "receipt": receipt}
    except (AppearanceVisionError, OSError, ValueError, subprocess.SubprocessError, TimeoutError) as exc:
        reason = exc.code if isinstance(exc, AppearanceVisionError) else _safe_failure_code(exc)
        receipt_status = "unrecognized" if isinstance(exc, AppearanceVisionError) and exc.code == "response_unrecognized" else "failed"
        receipt = store.apply_recognition(asset_id=asset_id, version=version, request_id=request_id,
                                          status=receipt_status, task_id=provider_task_id)
        if not receipt.get("accepted"):
            return {"accepted": False, "status": "stale", "reason": receipt.get("reason"),
                    "failure": reason, "task_id": provider_task_id, "sha256": image_hash}
        return {"accepted": False, "status": receipt_status, "reason": reason,
                "task_id": provider_task_id, "sha256": image_hash, "receipt": receipt}


def interrupt_appearance_recognition(
    root: str | os.PathLike[str], *, asset_id: str, version: int,
    request_id: str, task_id: str | None = None,
) -> dict[str, Any]:
    """Mark only the matching pending recognition failed after owner recovery."""
    if type(version) is not int or version < 1 or not isinstance(asset_id, str) or not asset_id.startswith("ast_"):
        raise AppearanceVisionError("INPUT_INVALID")
    if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise AppearanceVisionError("INPUT_INVALID")
    root_path = Path(root)
    if (not root_path.is_absolute() or not root_path.is_dir() or root_path.is_symlink()
            or not (root_path / "state.json").is_file() or (root_path / "state.json").is_symlink()):
        raise AppearanceVisionError("ASSET_ROOT_INVALID")
    if task_id is not None and (not isinstance(task_id, str) or not task_id.strip()
                                or len(task_id) > 200 or any(ord(c) < 32 for c in task_id)):
        raise AppearanceVisionError("INPUT_INVALID")
    store = AppearanceStore(root_path)
    current = store.read_current()
    recognition = current.get("recognition") or {}
    if (current.get("current_asset_id") != asset_id or current.get("version") != version
            or recognition.get("status") != "pending" or recognition.get("request_id") != request_id):
        return {"accepted": False, "status": "stale", "reason": "stale"}
    receipt = store.apply_recognition(asset_id=asset_id, version=version, request_id=request_id,
                                      status="failed", task_id=task_id)
    return {"accepted": receipt.get("accepted") is True,
            "status": "failed" if receipt.get("accepted") else "stale",
            "reason": "interrupted" if receipt.get("accepted") else receipt.get("reason"),
            "task_id": task_id, "receipt": receipt}


def dispatch_request(request: Any) -> dict[str, Any]:
    """Dispatch one stdin JSON request; used by both CLI and isolated tests."""
    allowed = {"operation", "root", "asset_id", "version", "request_id", "task_id",
               "timeout_seconds", "model", "effort"}
    if not isinstance(request, dict) or set(request) - allowed:
        raise AppearanceVisionError("INPUT_INVALID")
    required = {"root", "asset_id", "version", "request_id"}
    if not required.issubset(request):
        raise AppearanceVisionError("INPUT_INVALID")
    operation = request.get("operation", "recognize")
    if operation == "interrupt":
        return interrupt_appearance_recognition(
            request["root"], asset_id=request["asset_id"], version=request["version"],
            request_id=request["request_id"], task_id=request.get("task_id"),
        )
    if operation != "recognize":
        raise AppearanceVisionError("INPUT_INVALID")
    return recognize_appearance(
        request["root"], asset_id=request["asset_id"], version=request["version"],
        request_id=request["request_id"], task_id=request.get("task_id"),
        timeout_seconds=request.get("timeout_seconds", 180), model=request.get("model", "gpt-6.1-sol"),
        effort=request.get("effort", "high"),
    )


def main() -> int:
    """Read exactly one bounded JSON request from stdin and emit one JSON result."""
    if len(sys.argv) != 1:
        print(json.dumps({"accepted": False, "status": "failed", "reason": "stdin_only"}))
        return 2
    raw = sys.stdin.read(20_001)
    if len(raw) > 20_000:
        print(json.dumps({"accepted": False, "status": "failed", "reason": "input_too_large"}))
        return 2
    try:
        request = json.loads(raw)
        result = dispatch_request(request)
    except (json.JSONDecodeError, AppearanceVisionError, TypeError, ValueError) as exc:
        reason = exc.code if isinstance(exc, AppearanceVisionError) else "input_invalid"
        result = {"accepted": False, "status": "failed", "reason": reason}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


def _safe_failure_code(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return "provider_timeout"
    if isinstance(exc, AppearanceVisionError):
        return exc.code
    return "provider_failed"


def _validate_fields(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != set(_FIELDS):
        raise AppearanceVisionError("response_schema_invalid")
    result: dict[str, str] = {}
    for name in _FIELDS:
        item = value[name]
        if not isinstance(item, str) or len(item.strip()) > _MAX_FIELD_CHARS:
            raise AppearanceVisionError("response_schema_invalid")
        result[name] = item.strip()
    if not any(result[name] for name in _FIELDS[:-1]):
        raise AppearanceVisionError("response_unrecognized")
    return result


def _extract_json(text: str) -> dict[str, str]:
    if not isinstance(text, str) or not text.strip():
        raise AppearanceVisionError("response_empty")
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = re.sub(r"\A```(?:json)?\s*|\s*```\Z", "", candidate, flags=re.IGNORECASE)
    try:
        decoded = json.loads(candidate)
    except json.JSONDecodeError:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start < 0 or end <= start:
            raise AppearanceVisionError("response_schema_invalid") from None
        try:
            decoded = json.loads(candidate[start:end + 1])
        except json.JSONDecodeError:
            raise AppearanceVisionError("response_schema_invalid") from None
    return _validate_fields(decoded)


def _call_codex_vision(
    executable: str,
    image_path: Path,
    *,
    cwd: Path,
    model: str,
    effort: str,
    timeout_seconds: int,
) -> tuple[dict[str, str], str | None]:
    args = [executable, "app-server", "--stdio", "--config", "mcp_servers={}",
            "--config", "project_doc_max_bytes=0", "--config", "analytics.enabled=false"]
    for feature in _BLOCKED_FEATURES:
        args.extend(("--disable", feature))
    child = subprocess.Popen(args, cwd=str(cwd), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                             bufsize=1, shell=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert child.stdin is not None and child.stdout is not None and child.stderr is not None
    messages: queue.Queue[tuple[str, Any]] = queue.Queue()
    def read_stdout() -> None:
        try:
            for line in child.stdout:
                try:
                    messages.put(("message", json.loads(line)))
                except json.JSONDecodeError:
                    continue
        finally:
            messages.put(("stdout_closed", None))
    def read_stderr() -> None:
        # Drain without retaining provider diagnostics, which may contain paths.
        for _ in child.stderr:
            pass
    threading.Thread(target=read_stdout, daemon=True).start()
    threading.Thread(target=read_stderr, daemon=True).start()

    counter = 1
    request_ids: dict[int, str] = {}
    thread_id: str | None = None
    turn_id: str | None = None
    transcript: list[str] = []
    completed = False
    deadline = time.monotonic() + timeout_seconds

    def send(method: str, params: dict[str, Any], label: str | None = None) -> int:
        nonlocal counter
        req_id = counter
        counter += 1
        if label:
            request_ids[req_id] = label
        child.stdin.write(json.dumps({"id": req_id, "method": method, "params": params},
                                     ensure_ascii=False, separators=(",", ":")) + "\n")
        child.stdin.flush()
        return req_id

    def notify(method: str, params: dict[str, Any]) -> None:
        child.stdin.write(json.dumps({"method": method, "params": params},
                                     separators=(",", ":")) + "\n")
        child.stdin.flush()

    try:
        send("initialize", {"clientInfo": {"name": "appearance-vision", "title": "Appearance Vision",
                                             "version": "1.0.0"}, "capabilities": {}}, "initialize")
        while time.monotonic() < deadline:
            try:
                kind, message = messages.get(timeout=max(0.05, min(0.5, deadline - time.monotonic())))
            except queue.Empty:
                if child.poll() is not None:
                    break
                continue
            if kind == "stdout_closed":
                break
            if not isinstance(message, dict):
                continue
            req_id = message.get("id")
            if req_id in request_ids:
                label = request_ids.pop(req_id)
                if "error" in message:
                    raise AppearanceVisionError(f"{label}_failed")
                result = message.get("result") or {}
                if label == "initialize":
                    notify("initialized", {})
                    send("thread/start", {"cwd": str(cwd), "model": model, "ephemeral": True,
                                           "sandbox": "read-only", "approvalPolicy": "never"}, "thread")
                elif label == "thread":
                    thread = result.get("thread") or {}
                    thread_id = thread.get("id")
                    if not isinstance(thread_id, str) or thread.get("ephemeral") is not True:
                        raise AppearanceVisionError("ephemeral_thread_unconfirmed")
                    prompt = (
                        "Describe only visible traits of this image for the selected companion appearance. "
                        "Return one JSON object with exactly these string keys: hair, hair_color, clothing, "
                        "color_palette, distinctive_features, uncertain. Keep each value short. "
                        "Use empty strings for details not visible; put unresolved or obscured details in uncertain. "
                        "Do not infer personality, identity, or unseen details."
                    )
                    send("turn/start", {"threadId": thread_id, "model": model, "effort": effort,
                                         "input": [{"type": "text", "text": prompt},
                                                   {"type": "localImage", "path": str(image_path)}]}, "turn")
                elif label == "turn":
                    turn = result.get("turn") or {}
                    turn_id = turn.get("id") if isinstance(turn.get("id"), str) else None
                continue
            method = message.get("method")
            params = message.get("params") or {}
            if method == "item/completed":
                item = params.get("item") or {}
                text = item.get("text")
                if item.get("type") in {"agentMessage", "assistantMessage"} and isinstance(text, str):
                    transcript.append(text)
            elif method == "turn/completed":
                turn = params.get("turn") or {}
                if isinstance(turn.get("id"), str):
                    turn_id = turn["id"]
                for item in turn.get("items", []):
                    if isinstance(item, dict) and item.get("type") in {"agentMessage", "assistantMessage"}:
                        if isinstance(item.get("text"), str):
                            transcript.append(item["text"])
                completed = True
                break
            elif method == "error":
                raise AppearanceVisionError("provider_server_error")
        if not completed:
            if time.monotonic() >= deadline:
                raise TimeoutError()
            raise AppearanceVisionError("provider_incomplete")
        # app-server reports an assistant item once as a notification and may
        # repeat it in the terminal turn snapshot; collapse those duplicates.
        fields = _extract_json("\n".join(dict.fromkeys(transcript)))
        return fields, f"{thread_id or 'thread'}:{turn_id or 'turn'}"
    finally:
        try:
            child.stdin.close()
        except OSError:
            pass
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)


if __name__ == "__main__":
    raise SystemExit(main())

