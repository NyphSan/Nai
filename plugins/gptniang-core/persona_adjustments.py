"""Explicit owner edits from the authenticated loopback persona panel."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from datetime import datetime
from contextlib import closing
from uuid import uuid4

from persona_daily_experiences import _desktop_constants, _load_module, _resolve_binding, _validate_catalog


EDITABLE = {"quiet_start_hour", "quiet_end_hour", "daily_limit"}
PERSONA_MAX_BYTES = 16 * 1024
PERSONA_CONSUMERS = (
    "companion_model.generate",
    "companion_group_model.generate",
    "gptniang-core.desktop_hook.UserPromptSubmit",
)


def _persona_path(project):
    from bridge import PERSONA_RELATIVE
    return project / PERSONA_RELATIVE


def _read_persona(path):
    try:
        current = path
        while True:
            if current.is_symlink() or (hasattr(current, "is_junction") and current.is_junction()):
                raise OSError("persona unavailable")
            if current == current.parent:
                break
            current = current.parent
        metadata = path.stat(follow_symlinks=False)
        if (path.resolve(strict=True) != path or not stat.S_ISREG(metadata.st_mode)
                or metadata.st_nlink != 1):
            raise OSError("persona unavailable")
        if metadata.st_size > PERSONA_MAX_BYTES:
            raise OSError("persona too large")
        raw = path.read_bytes()
        text = raw.decode("utf-8")
        if not text.strip() or "\x00" in text:
            raise OSError("persona invalid")
        return raw, text, hashlib.sha256(raw).hexdigest()
    except (OSError, UnicodeError) as exc:
        raise AdjustmentRefused("persona_unavailable", 503) from exc


def _read_consumption_receipt(receipt_path, card_path, saved_version, expected_consumer=None):
    try:
        metadata = receipt_path.stat(follow_symlinks=False)
        if (receipt_path.is_symlink() or (hasattr(receipt_path, "is_junction") and receipt_path.is_junction())
                or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size > 4096):
            return None
        evidence = json.loads(receipt_path.read_text(encoding="utf-8"))
        consumer = evidence.get("consumer")
        digest = evidence.get("sha256")
        loaded_at = evidence.get("loaded_at")
        if (evidence.get("schema") != "companion-persona-consumption-v1"
                or evidence.get("stage") not in (None, "prompt_assembled")
                or evidence.get("source") != str(card_path.resolve(strict=True))
                or consumer not in PERSONA_CONSUMERS
                or (expected_consumer is not None and consumer != expected_consumer)
                or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or not isinstance(loaded_at, str) or len(loaded_at) > 40):
            return None
        parsed = datetime.fromisoformat(loaded_at.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return {"status": "current" if digest == saved_version else "stale", "sha256": digest,
                "loaded_at": loaded_at, "consumer": consumer, "_sort": parsed.timestamp()}
    except (OSError, ValueError, TypeError):
        return None


def role_card_settings(payload=None):
    """Read or owner-save the one canonical public role card with hash CAS."""
    desktop = _desktop_constants()
    root, _ = _resolve_binding()
    path = _persona_path(desktop.PROJECT_ROOT)
    journal = _runtime_module(desktop.PROJECT_ROOT, "companion_journal")

    def result():
        raw, text, version = _read_persona(path)
        receipt_by_consumer = {}
        receipt_path = path.parent / "persona-consumption.json"
        legacy = _read_consumption_receipt(receipt_path, path, version)
        if legacy:
            receipt_by_consumer[legacy["consumer"]] = legacy
        receipt_dir = path.parent / "persona-consumption"
        try:
            if (receipt_dir.is_symlink() or (hasattr(receipt_dir, "is_junction") and receipt_dir.is_junction())
                    or receipt_dir.resolve(strict=True) != receipt_dir):
                raise OSError("receipt directory unavailable")
            for consumer in PERSONA_CONSUMERS:
                key = hashlib.sha256(consumer.encode("utf-8")).hexdigest()[:32]
                item = _read_consumption_receipt(receipt_dir / f"{key}.json", path, version, consumer)
                if item and (consumer not in receipt_by_consumer or item["_sort"] >= receipt_by_consumer[consumer]["_sort"]):
                    receipt_by_consumer[consumer] = item
        except OSError:
            pass
        consumptions = sorted(receipt_by_consumer.values(), key=lambda item: item["_sort"], reverse=True)
        for item in consumptions:
            item.pop("_sort", None)
        receipt = consumptions[0] if consumptions else {"status": "unknown", "sha256": None,
            "loaded_at": None, "consumer": None}
        return {"source": path.relative_to(desktop.PROJECT_ROOT).as_posix(), "text": text,
                "version": version, "saved_sha256": version, "consumption": receipt,
                "consumptions": consumptions}

    if payload is None:
        return result()
    if (set(payload) != {"text", "version"} or not isinstance(payload.get("text"), str)
            or not isinstance(payload.get("version"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", payload["version"])):
        raise AdjustmentRefused("invalid_persona", 400)
    text = payload["text"]
    raw = text.encode("utf-8")
    if not text.strip() or "\x00" in text or len(raw) > PERSONA_MAX_BYTES:
        raise AdjustmentRefused("invalid_persona", 400)
    with journal._root_lock(root):
        _, _, version = _read_persona(path)
        if payload["version"] != version:
            raise AdjustmentRefused("version_conflict", 409)
        if hashlib.sha256(raw).hexdigest() != version:
            fd, temporary = tempfile.mkstemp(prefix=".wakaba_mutsumi.", suffix=".tmp", dir=path.parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
        return result()


class AdjustmentRefused(ValueError):
    def __init__(self, code: str, status: int):
        super().__init__(code)
        self.status = status


def _runtime_module(project, name):
    return _load_module(project / "tools/companion-runtime" / f"{name}.py", name)


def activity_settings(payload=None):
    desktop = _desktop_constants()
    root, _ = _resolve_binding()
    runtime = _runtime_module(desktop.PROJECT_ROOT, "companion_runtime")
    journal = _runtime_module(desktop.PROJECT_ROOT, "companion_journal")

    def read():
        config = runtime._validate_config(journal._load_config(root))
        if config["thread_id"] != desktop.OWNER_SESSION_ID:
            raise AdjustmentRefused("owner_binding_unavailable", 403)
        return config

    if payload is None:
        return runtime.heartbeat_settings(read())
    if (set(payload) != EDITABLE | {"version"} or any(type(payload[key]) is not int for key in EDITABLE)
            or payload["quiet_end_hour"] >= payload["quiet_start_hour"]):
        raise AdjustmentRefused("invalid_settings", 400)
    with journal._root_lock(root):
        config = read()
        original = runtime.heartbeat_settings(config)
        if payload["version"] != original["version"]:
            raise AdjustmentRefused("version_conflict", 409)
        config.update({key: payload[key] for key in EDITABLE})
        try:
            runtime._validate_config(config)
        except runtime.RuntimeErrorSafe as exc:
            raise AdjustmentRefused("invalid_settings", 400) from exc
        updated = runtime.heartbeat_settings(config)
        if updated != original:
            journal._write_config_atomic(root / "config.json", config)
        return updated


def drawing_settings(payload=None):
    from bridge import CompanionBridge

    desktop = _desktop_constants()
    root, scopes = _resolve_binding()
    peer = next(json.loads(encoded)["conversationId"] for label, _, encoded in scopes if label == "owner_private")
    project = desktop.PROJECT_ROOT
    bridge = CompanionBridge(project, root, surface="owner")
    manager = str(project / "tools/companion-runtime/companion_manage.mjs")
    status_args = [manager, "status", "--root", str(root), "--session-id", desktop.OWNER_SESSION_ID]
    review_args = [manager, "private-capability", "--root", str(root), "--peer", peer]

    def review():
        result = bridge._run_json_command([*review_args, "--disable"], project)
        if result.get("status") != "review" or not re.fullmatch(r"[a-f0-9]{24}", result.get("version", "")):
            raise AdjustmentRefused("drawing_configuration_unavailable", 503)
        return result

    def receiver():
        return bridge._run_json_command(status_args, project).get("receiver", {})

    def safely_stopped(state):
        child = state.get("child")
        return (state.get("status") == "status" and state.get("user_stopped") is True
                and state.get("controller_lock") is None and state.get("worker_lease_matches") is False
                and (child is None or child.get("terminal_at")))

    if payload is not None:
        if (set(payload) != {"enabled", "version"} or type(payload["enabled"]) is not bool
                or not isinstance(payload["version"], str) or not re.fullmatch(r"[a-f0-9]{24}", payload["version"])):
            raise AdjustmentRefused("invalid_settings", 400)
        journal = _runtime_module(project, "companion_journal")
        with journal._root_lock(root):
            if not safely_stopped(receiver()):
                raise AdjustmentRefused("drawing_receiver_not_stopped", 409)
            flag = "--enable" if payload["enabled"] else "--disable"
            result = bridge._run_json_command(
                [*review_args, flag, "--apply", "--expected-version", payload["version"]], project,
                refusal_command="private-capability")
            if result.get("status") != "configured":
                if result.get("reason") in {"config_version_conflict", "config_changed_during_apply"}:
                    raise AdjustmentRefused("version_conflict", 409)
                raise AdjustmentRefused("drawing_configuration_failed", 503)
    first = review()
    state = receiver()
    saved = review()
    adopted = (first["version"] == saved["version"] and state.get("receiver_ready") is True
               and state.get("config_current") is True)
    return {"configured_enabled": saved["currentEnabled"], "version": saved["version"],
            "effective_version": saved["version"] if adopted else None, "editable": bool(safely_stopped(state))}


def owner_setup_status():
    from bridge import CompanionBridge, PERSONA_RELATIVE, _safe_file

    desktop = _desktop_constants()
    root, _ = _resolve_binding()
    project = desktop.PROJECT_ROOT
    bridge = CompanionBridge(project, root, surface="owner")
    persona = bridge._persona(False)
    if persona.get("status") == "ok":
        raw = _safe_file(project / PERSONA_RELATIVE, maximum=128 * 1024)
        persona = {"status": "configured", "source": persona["source"], "version": hashlib.sha256(raw).hexdigest()}
    runtime = str(project / "tools/companion-runtime")
    if runtime not in sys.path:
        sys.path.append(runtime)
    from companion_exploration import _heartbeat_config
    from companion_bilibili_auth import read_bili_auth_status

    auth_path = _heartbeat_config(root).get("bili_auth_file")
    try:
        authorization = read_bili_auth_status(auth_path) if auth_path else {}
    except (OSError, ValueError, RuntimeError):
        authorization = {}
    return {"persona": persona, "bilibili": {"bound": auth_path is not None,
            "configured": authorization.get("configured") is True, "saved_at": authorization.get("saved_at")}}


def correct_experience(payload):
    if (set(payload) != {"scope", "source_id", "revision", "summary"}
            or not isinstance(payload["source_id"], str) or not 1 <= len(payload["source_id"]) <= 120
            or type(payload["revision"]) is not int or payload["revision"] < 1
            or not isinstance(payload["summary"], str) or not 1 <= len(payload["summary"].strip()) <= 500):
        raise AdjustmentRefused("invalid_correction", 400)
    desktop = _desktop_constants()
    root, scopes = _resolve_binding()
    bound = next(((key, json.loads(encoded)) for label, key, encoded in scopes if label == payload["scope"]), None)
    if bound is None:
        raise AdjustmentRefused("scope_refused", 403)
    scope_key, scope = bound
    learning = _runtime_module(desktop.PROJECT_ROOT, "companion_learning")
    catalog = learning._catalog()
    database = catalog._database_path(root, create=False)
    if not database.is_file():
        raise AdjustmentRefused("source_unavailable", 404)
    with closing(catalog._connect_readwrite(database)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if not _validate_catalog(connection, desktop.OWNER_SESSION_ID):
            raise AdjustmentRefused("owner_binding_unavailable", 403)
        learning._validate_catalog_scope(connection, json.dumps(scope, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        row = connection.execute("""SELECT c.candidate_id,c.revision,c.state,e.state,e.event_json
            FROM experience_candidates c JOIN experience_events e ON e.scope_key=c.scope_key
            AND e.event_id=c.event_id AND e.candidate_id=c.candidate_id AND e.source_hash=c.source_hash
            WHERE c.scope_key=? AND c.event_id=?""", (scope_key, payload["source_id"])).fetchone()
        if row is None:
            raise AdjustmentRefused("source_unavailable", 404)
        candidate_id, revision, candidate_state, event_state, encoded_event = row
        if revision != payload["revision"] or candidate_state != "current" or event_state != "settled":
            raise AdjustmentRefused("version_conflict", 409)
        actor = json.loads(encoded_event).get("actor_id")
        owner_actor = scope["conversationId"] if scope["kind"] == "private" else "owner"
        if actor != owner_actor:
            raise AdjustmentRefused("source_actor_refused", 403)
        summary = payload["summary"].strip()
        event_id = f"owner-panel:{uuid4()}"
        digest = hashlib.sha256(f"{event_id}\0{summary}".encode()).hexdigest()
        event = {"event_id": event_id, "source_hash": digest, "occurred_at": learning._now(),
                 "actor_id": actor, "event_kind": "owner_correction",
                 "facts": "人物面板明确提交更正：" + summary, "outcome": "owner_panel_correction"}
        learning._experience(connection, scope_key, "experience_enqueue", event, owner_panel=True)
        result = learning._experience(connection, scope_key, "experience_correct", {
            "candidate_id": candidate_id, "expected_revision": revision, "correction_event_id": event_id,
            "correction_source_hash": digest, "replacement_summary": summary,
        })
    return {"source_id": event_id, "revision": result["revision"]}
