"""Scoped lifecycle controls for the owner administration panel.

This module only invokes the repository's existing companion manager.  It does
not start a service while inspecting it, and the reload transaction is written
around injectable call/status/sleep seams so tests never touch a live runtime.
"""
from __future__ import annotations

import json
import hashlib
import sqlite3
import time
import sys
from datetime import datetime, timezone
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

from bridge import CompanionBridge


_ACTIONS = {
    "online": (("stop", "停止"), ("pause", "暂停")),
    "stopped": (("start", "启动"),),
    "paused": (("resume", "恢复"),),
    "unknown": (),
}
_COMMANDS = {"status", "start", "stop", "pause", "resume"}
_MANAGER = Path("tools/companion-runtime/companion_manage.mjs")
_WAIT_SECONDS = 8.0
_POLL_SECONDS = 0.2


def _scope_args(scope: dict[str, Any]) -> tuple[str, Path, str]:
    if type(scope) is not dict or scope.get("kind") not in ("private", "group"):
        raise ValueError("scope_invalid")
    root = Path(scope.get("root", "")).absolute()
    session = scope.get("session")
    identifier = scope.get("id")
    if not root.is_absolute() or not isinstance(session, str) or not session.strip():
        raise ValueError("scope_invalid")
    if not isinstance(identifier, str) or not identifier.strip():
        raise ValueError("scope_invalid")
    return scope["kind"], root, session


def service_call(project, profile, scope, command):
    """Call one exact scope using the original CompanionBridge command runner."""
    if command not in _COMMANDS:
        return {"status": "refused", "reason": "command_invalid"}
    try:
        kind, root, session = _scope_args(scope)
        project_root = Path(project).resolve(strict=True)
        profile_root = Path(profile).resolve(strict=True)
        manager = (project_root / _MANAGER).resolve(strict=True)
        if not manager.is_file():
            return {"status": "unavailable", "reason": "manager_unavailable"}
        if (profile_root/".companion-runtime-test-profile").is_file() and command != "status":
            return {"status":"refused","reason":"isolated_runtime_control_disabled"}
        bridge = CompanionBridge(project_root, profile_root)
        group = kind == "group"
        if not group and command == "resume":
            service = (project_root / "tools/companion-runtime/companion_listener_service.mjs").resolve(strict=True)
            return bridge._run_json_command([str(service), "resume", "--root", str(root), "--session-id", session], project_root)
        manager_command = f"group-{command}" if group else command
        argv = [str(manager), manager_command, "--root", str(root), "--session-id", session]
        if group and command == "start":
            argv += ["--max-seconds","86400","--max-messages","100"]
        # The manager accepts direct group scopes. Do not substitute a different
        # route key or infer one from profile contents.
        if command=="start":
            return bridge._run_json_command(argv,project_root,environment={"COMPANION_ACTOR_PROTOCOL":"2"})
        return bridge._run_json_command(argv, project_root)
    except Exception:
        return {"status": "unavailable", "reason": "service_call_unavailable"}


def _child_status(result: dict[str, Any], kind: str) -> dict[str, Any]:
    if kind == "group":
        worker = result.get("worker") if type(result.get("worker")) is dict else {}
        supervisor = result.get("supervisor") if type(result.get("supervisor")) is dict else {}
        ctl = supervisor.get("controller") if type(supervisor.get("controller")) is dict else {}
        supervisor_worker = supervisor.get("worker") if type(supervisor.get("worker")) is dict else {}
        return {**worker, "controller": ctl, "supervisor_worker": supervisor_worker, "supervisor": supervisor}
    receiver = result.get("receiver") if type(result.get("receiver")) is dict else {}
    state = result.get("state") if type(result.get("state")) is dict else {}
    return {**receiver, "markers": state}


def _read_json(path: Path):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
            return None
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if type(value) is dict else None
    except (OSError, ValueError, UnicodeError):
        return None


def _private_learning_activity(root: Path, session: str) -> list[dict[str, Any]]:
    """Include real internal leases in the same private reload guard, read-only."""
    file = root / 'runtime-data' / 'companion-memory' / 'catalog.sqlite3'
    if not file.is_file():
        return []
    if file.is_symlink():
        raise sqlite3.DatabaseError('learning_catalog_unverified')
    route = _read_json(root / 'qq-private.json') or {}
    if route.get('thread_id') != session:
        return []
    runtime = str(Path(__file__).resolve().parents[2] / 'tools' / 'companion-runtime')
    if runtime not in sys.path:
        sys.path.insert(0, runtime)
    from companion_learning import _normalize_scope
    key, _ = _normalize_scope(dict(personaId='wakaba_mutsumi', sessionId=session, kind='private',
                                  conversationId=route.get('master_qq'), botId=route.get('bot_qq')))
    with closing(sqlite3.connect(file.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='companion_learning_agenda'").fetchone():
            return []
        rows = db.execute("SELECT agenda_id,status,lease_until FROM companion_learning_agenda WHERE scope_key=? AND status IN ('claimed','running')", (key,)).fetchall()
    now = datetime.now(timezone.utc)
    return [{'key': identity, 'state': state, 'kind': 'internal_learning'}
            for identity, state, until in rows
            if until and datetime.fromisoformat(until.replace('Z', '+00:00')) > now]


def _scope_activity(scope: dict[str, Any]) -> dict[str, Any]:
    """Read the selected scope's inbound and deferred records without replaying them."""
    kind, root, _session = _scope_args(scope)
    base = root / ("qq-worker-state" if kind == "private" else "qq-group-worker-state")
    identity = None
    if kind == "group":
        identity_row = _read_json(base / "identity.json")
        identity = identity_row.get("identity") if identity_row else None
        if not isinstance(identity, str) or len(identity) != 64 or any(c not in "0123456789abcdef" for c in identity):
            return {"inbound": [], "tasks": [], "maintenance_hold_keys": [], "inbound_active": False,
                    "task_active": False, "verified": False}
    jobs = []
    events = base / "events" if kind == "private" else base / identity
    if events.exists() and (events.is_symlink() or not events.is_dir()):
        return {"inbound": [], "tasks": [], "maintenance_hold_keys": [], "inbound_active": False,
                "task_active": False, "verified": False}
    try:
        paths = list(events.glob("*.json")) if events.is_dir() else []
    except OSError:
        return {"inbound": [], "tasks": [], "maintenance_hold_keys": [], "inbound_active": False,
                "task_active": False, "verified": False}
    for path in paths:
        row = _read_json(path)
        if row is None:
            return {"inbound": jobs, "tasks": [], "maintenance_hold_keys": [], "inbound_active": False,
                    "task_active": False, "verified": False}
        state = row.get("status")
        if state not in {"pending", "generating", "reply_ready", "attempting", "unknown"}:
            continue
        jobs.append({"key": row.get("key", path.stem), "state": state,
                     "attempt_exhausted": row.get("attempt_exhausted") is True,
                     "generation_attempts": row.get("generation_attempts")})
    holds = []
    if kind == "group":
        marker_path = base / f"maintenance-pending-{identity}.json"
        try:
            if marker_path.is_symlink() or not marker_path.is_file() or marker_path.stat().st_size > 2 * 1024 * 1024:
                marker = None
            else:
                marker = json.loads(marker_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, UnicodeError):
            marker = None
        if type(marker) in (dict, list):
            entries = marker if type(marker) is list else [marker]
            # Dict marker is the current format; malformed entries are ignored as
            # holds, so they remain blockers instead of being silently excluded.
            for entry in entries:
                if type(entry) is not dict:
                    continue
                key = entry.get("key")
                if not isinstance(key, str) or not key or entry.get("identity") != identity:
                    continue
                source = _read_json(base / identity / f"{key}.json")
                if source and source.get("key") == key and source.get("status") == "pending" \
                        and source.get("reason") == "generation_interrupted" \
                        and source.get("input_sha256") == entry.get("input_sha256") \
                        and source.get("agent_run_id") == entry.get("run_id"):
                    holds.append(key)
    runs = []
    dbs = [base / "accepted-ledger.sqlite"] if kind == "private" else list(base.glob("terminal-*.sqlite"))
    for db in dbs:
        if db.is_symlink() or not db.is_file():
            continue
        try:
            with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.5) as conn:
                runs.extend(conn.execute("SELECT run_id FROM visible_agent_runs WHERE status IN ('queued','running')").fetchall())
        except (sqlite3.Error, OSError):
            # Missing tables are an ordinary older-schema case; unreadable DBs
            # make the activity snapshot unavailable rather than safe by default.
            try:
                with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.5) as conn:
                    conn.execute("PRAGMA schema_version").fetchone()
            except sqlite3.Error:
                return {"inbound": jobs, "tasks": [], "maintenance_hold_keys": holds,
                        "inbound_active": False, "task_active": False, "verified": False}
    deferred = []
    deferred_dbs = [base / "deferred-tasks.sqlite"] if kind == "private" else list(base.glob("deferred-*.sqlite"))
    for db in deferred_dbs:
        if db.is_symlink() or not db.is_file():
            continue
        try:
            with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.5) as conn:
                cols = {row[1] for row in conn.execute("PRAGMA table_info(deferred_tasks)")}
                fields = [name for name in ("task_id", "status", "consumption_state") if name in cols]
                if not fields:
                    continue
                for row in conn.execute("SELECT " + ",".join(fields) + " FROM deferred_tasks"):
                    item = dict(zip(fields, row))
                    deferred.append({"key": item.get("task_id"), "state": item.get("status"),
                                     "consumption_state": item.get("consumption_state")})
        except sqlite3.Error:
            return {"inbound": jobs, "tasks": deferred, "maintenance_hold_keys": holds,
                    "inbound_active": False, "task_active": False, "verified": False}
    run_items = [{"key": row[0], "state": "active"} for row in runs]
    inbound_active = any(item["state"] in {"generating", "reply_ready", "attempting"}
                         or item["state"] == "pending" and not (item["attempt_exhausted"]
                         and isinstance(item["generation_attempts"], int) and item["generation_attempts"] >= 2)
                         for item in jobs if item["key"] not in holds)
    try:
        internal_actions = _private_learning_activity(root, _session) if kind == 'private' else []
    except (sqlite3.Error, ValueError, TypeError):
        return {"inbound": jobs, "tasks": deferred, "inbound_active": False,
                "task_active": False, "verified": False, "maintenance_hold_keys": holds}
    task_active = bool(run_items) or bool(internal_actions) or any(item["state"] in {"pending", "claimed", "delivering"}
        or item.get("consumption_state") == "delivering"
        or item["state"] == "ready" and item.get("consumption_state") not in {"consumed", "attention"}
        for item in deferred)
    return {"inbound": [*jobs, *run_items], "tasks": deferred,
            "maintenance_hold_keys": holds, "inbound_active": inbound_active,
            "task_active": task_active, "verified": True, "internal_actions": internal_actions}


def _normal_state(result: dict[str, Any], details: dict[str, Any], kind: str,
                  scope: dict[str, Any]) -> tuple[str, bool, bool, str | None]:
    if result.get("status") in ("unavailable", "refused"):
        return "unknown", False, False, str(result.get("reason") or result.get("status"))
    controller = details.get("controller") if type(details.get("controller")) is dict else {}
    supervisor_worker = details.get("supervisor_worker") if type(details.get("supervisor_worker")) is dict else {}
    if kind == "private":
        active = (details.get("controller_alive") == "alive" or details.get("worker_alive") == "alive"
                  or details.get("receiver_ready") is True)
        ready = (details.get("receiver_ready") is True and details.get("config_current") is True
                 and details.get("worker_lease_matches") is True and details.get("ready_observed") is True)
    else:
        active = (details.get("process_alive") is True or controller.get("state") == "running"
                  or supervisor_worker.get("state") == "running")
        ready = (details.get("process_verified") is True and details.get("authenticated") is True
                 and details.get("connection") == "authenticated" and details.get("paused") is not True
                 and details.get("stopped") is not True and controller.get("state") == "running"
                 and supervisor_worker.get("state") == "running")
    markers = details.get("markers") if type(details.get("markers")) is dict else {}
    paused = details.get("paused") is True or markers.get("userStop") is True
    stopped = details.get("stopped") is True or markers.get("temporaryStop") is True
    if stopped and active:
        return "stopping", True, False, None
    if paused and not (kind == "group" and stopped):
        return "paused", active, False, None
    if active:
        return "online", True, ready, None
    if kind == "private":
        root = Path(scope["root"])
        state_dir = root / "qq-worker-state"
        try:
            state_dir.lstat()
            state_dir_valid = state_dir.is_dir() and not state_dir.is_symlink() and state_dir.resolve(strict=True) == state_dir
        except FileNotFoundError:
            state_dir_valid = True
        except OSError:
            state_dir_valid = False
        if not state_dir_valid:
            return "unknown", False, False, "lock_state_unverified"
        locks_absent = not any((state_dir / name).exists() or (state_dir / name).is_symlink()
                               for name in ("controller.lock", "worker.lock"))
        child = details.get("child") if type(details.get("child")) is dict else None
        controller_absent = locks_absent and details.get("controller_lock") is None \
            and details.get("controller_alive") in ("dead", "unknown")
        worker_absent = locks_absent and (details.get("worker_alive") == "dead" or child is None
            or (type(child.get("terminal_at")) is str and bool(child.get("terminal_at"))))
        absent = controller_absent and worker_absent
    else:
        absent = (controller.get("state") == "absent" and supervisor_worker.get("state") == "absent"
                  and details.get("lock_present") is False)
    if stopped and absent:
        return "stopped", False, False, None
    status = details.get("status")
    if status in ("configured", "not_running", "absent", "stopped", "paused") and absent:
        return "stopped", False, False, None
    return "unknown", False, False, "state_unverified"


def service_status(project, profile, scope):
    try:
        kind, _root, _session = _scope_args(scope)
    except Exception:
        return {"state": "unknown", "actions": [], "reason": "scope_invalid", "ready": False, "active": False}
    result = service_call(project, profile, scope, "status")
    details = _child_status(result if type(result) is dict else {}, kind)
    state, active, ready, reason = _normal_state(result if type(result) is dict else {}, details, kind, scope)
    actions = _ACTIONS.get(state, ()) if kind == "group" else tuple(
        pair for pair in _ACTIONS.get(state, ()) if pair[0] in ("start", "stop"))
    if kind == "group" and scope.get("route_active") is False:
        actions = tuple(pair for pair in actions if pair[0] not in ("start", "resume"))
    response = {"state": state, "actions": [{"id": key, "label": label} for key, label in actions],
                "ready": ready, "active": active}
    for key in ("authenticated", "connection", "process_verified", "process_alive", "lease_valid",
                "lock_present", "controller_alive", "worker_alive", "receiver_ready", "ready_observed",
                "config_current", "worker_lease_matches"):
        value = details.get(key)
        if type(value) in (bool, str):
            response[key] = value
    if reason:
        response["reason"] = reason
    # Expose only the small allowlist needed by the reload guard/UI.
    for key in ("pending", "attempting", "unknown", "control_revision", "paused", "stopped", "markers",
                "process_alive", "lock_present", "ready_observed", "reading", "tasks", "activity"):
        value = details.get(key)
        if type(value) in (bool, int, str, list, dict) and key not in ("reading",):
            response[key] = value
    if type(details.get("activity")) is dict:
        response["activity"] = details["activity"]
    else:
        try:
            response["activity"] = _scope_activity(scope)
            if response["activity"].get("verified") is not True:
                response["reason"] = "activity_unverified"
                response["state"] = "unknown"
                response["active"] = False
        except Exception:
            response["activity"] = {"verified": False}
            response["reason"] = "activity_unverified"
            response["state"] = "unknown"
            response["active"] = False
    return response


def service_action(project, profile, scope, action):
    if action not in _COMMANDS - {"status"}:
        return {"state": "unavailable", "reason": "action_invalid"}
    try:
        kind, _root, _session = _scope_args(scope)
    except Exception:
        return {"state": "unavailable", "reason": "scope_invalid"}
    if kind == "private" and action == "pause":
        return {"state": "unavailable", "reason": "action_unsupported"}
    if kind == "group" and action in ("start", "resume") and scope.get("route_active") is False:
        return {"state": "unavailable", "reason": "route_inactive"}
    if kind == "private" and action == "start":
        try:
            root = Path(scope["root"])
            stop_marker = root / "worker-private.stop"
            user_marker = root / "worker-private.user-stop"
            if user_marker.exists() or user_marker.is_symlink():
                return {"state": "unavailable", "reason": "user_stop_preserved"}
            if stop_marker.exists() or stop_marker.is_symlink():
                if stop_marker.is_symlink() or not stop_marker.is_file():
                    return {"state": "unavailable", "reason": "user_or_unverified_stop"}
                marker_bytes = stop_marker.read_bytes()
                marker = json.loads(marker_bytes.decode("utf-8"))
                if type(marker) is not dict or marker.get("role") != "qq_private_worker" or marker.get("thread_id") != scope["session"]:
                    return {"state": "unavailable", "reason": "stop_marker_scope_mismatch"}
                marker_digest = hashlib.sha256(marker_bytes).hexdigest()
                if user_marker.exists() or user_marker.is_symlink() or not stop_marker.is_file() \
                        or hashlib.sha256(stop_marker.read_bytes()).hexdigest() != marker_digest:
                    return {"state": "unavailable", "reason": "stop_ownership_lost"}
                resumed = service_call(project, profile, scope, "resume")
                if type(resumed) is not dict or resumed.get("status") != "resumed":
                    return {"state": "unavailable", "reason": "resume_unconfirmed"}
                if stop_marker.exists() or user_marker.exists() or user_marker.is_symlink():
                    return {"state": "unavailable", "reason": "stop_state_changed"}
        except Exception:
            return {"state": "unavailable", "reason": "stop_marker_unverified"}
    result = service_call(project, profile, scope, action)
    if kind == "group" and isinstance(result,dict) and isinstance(result.get("worker"),dict) and action in ("stop","pause","resume"):
        result = result["worker"]
    if type(result) is not dict or result.get("status") in ("unavailable", "refused"):
        return {"state": "unavailable", "reason": (result.get("reason") if type(result) is dict else None) or "action_unavailable"}
    status = result.get("status")
    if status in ("started", "already_running", "already_ready", "resumed"):
        state = "pending" if action == "start" else "online"
    elif status in ("stopped", "paused"):
        state = status
    else:
        state = "pending"
    return {"state": state, "reason": result.get("reason")} if result.get("reason") else {"state": state}


def _activity_reason(status: dict[str, Any]) -> str | None:
    """Reject only current in-flight or resumable work; historical UNKNOWN is inert."""
    activity = status.get("activity")
    if type(activity) is not dict:
        return "activity_unverified"
    if activity.get("verified") is not True:
        return "activity_unverified"
    if activity.get("inbound_active") is True or activity.get("task_active") is True:
        return "work_in_flight"
    holds = activity.get("maintenance_hold_keys", [])
    holds = set(holds) if type(holds) is list and all(isinstance(item, str) for item in holds) else set()
    for key in ("inbound", "tasks"):
        entries = activity.get(key)
        if type(entries) is not list:
            return "activity_unverified"
        for item in entries:
            if type(item) is not dict:
                return "activity_unverified"
            item_key = item.get("key")
            state = item.get("state") or item.get("status")
            if item_key in holds:
                continue
            if key == "inbound" and state == "pending" and item.get("attempt_exhausted") is True \
                    and type(item.get("generation_attempts")) is int and item["generation_attempts"] >= 2:
                continue
            if key == "tasks" and state == "ready" and item.get("consumption_state") in ("consumed", "attention"):
                continue
            if key == "tasks" and state == "pending" and item.get("consumption_state") in ("consumed", "attention"):
                continue
            if state in ("pending", "queued", "ready", "resumable", "attempting", "active", "processing", "claimed", "delivering"):
                return "work_resumable" if state not in ("attempting", "active", "processing") else "work_in_flight"
    return None


def _ready(status: Any, kind: str) -> bool:
    if type(status) is not dict or status.get("ready") is not True:
        return False
    if kind == "private":
        return (status.get("receiver_ready") is True and status.get("config_current") is True
                and status.get("worker_lease_matches") is True and status.get("ready_observed") is True)
    return (status.get("authenticated") is True and status.get("connection") == "authenticated"
            and status.get("process_verified") is True and status.get("process_alive") is True)


def _wait_until_ready(status_reader, project, profile, scope, kind, wait_seconds, poll_seconds, sleep):
    deadline = time.monotonic() + max(0.0, min(float(wait_seconds), 30.0))
    while True:
        current = status_reader(project, profile, scope)
        if _ready(current, kind):
            return {"state": "current", "available": True}
        evidence = {"state": current.get("state") if type(current) is dict else "unknown",
                    "authenticated": current.get("authenticated") if type(current) is dict else None,
                    "connection": current.get("connection") if type(current) is dict else None,
                    "process_verified": current.get("process_verified") if type(current) is dict else None}
        if type(current) is dict and (current.get("state") in ("paused", "stopped", "unknown")
                                      or current.get("active") is False):
            return {"state": "pending", "available": True, "reason": "saved_restart_pending", "readiness": evidence}
        if time.monotonic() >= deadline:
            return {"state": "pending", "available": True, "reason": "saved_restart_pending", "readiness": evidence}
        sleep(max(0.01, min(float(poll_seconds), 1.0)))


def _control_revision(status: dict[str, Any]) -> int | None:
    value = status.get("control_revision")
    return value if type(value) is int and value >= 0 else None


def apply_reload(project, profile, scope, write: Callable[[], Any], *,
                 status_reader: Callable = service_status,
                 action_runner: Callable = service_action,
                 wait_seconds: float = _WAIT_SECONDS,
                 poll_seconds: float = _POLL_SECONDS,
                 sleep: Callable[[float], None] = time.sleep):
    """Apply a config write only after the original scoped service is safely idle.

    ``write`` may return ``False`` if its compare-and-swap base changed. Tests and
    callers may inject status/action/sleep functions; none of the injected paths
    starts a production process unless the caller explicitly runs this function
    with the real default adapters.
    """
    try:
        kind, _root, _session = _scope_args(scope)
        before = status_reader(project, profile, scope)
    except Exception:
        return {"state": "unavailable", "available": False, "reason": "status_unavailable"}
    if type(before) is not dict or before.get("state") == "unknown":
        return {"state": "unavailable", "available": False, "reason": "state_unverified"}
    block = _activity_reason(before)
    if block:
        return {"state": "pending", "available": False, "reason": block}
    was_online = before.get("state") == "online"
    original_revision = _control_revision(before)
    stop_revision = original_revision
    private_marker = None
    if was_online:
        if kind == "group" and scope.get("route_active") is False:
            return {"state": "pending", "available": False, "reason": "route_inactive"}
        if kind == "private":
            markers = before.get("markers")
            if type(markers) is not dict or markers.get("temporaryStop") or markers.get("userStop"):
                return {"state": "unavailable", "available": False, "reason": "stop_ownership_unverified"}
        if kind == "group" and original_revision is None:
            return {"state": "unavailable", "available": False, "reason": "control_unverified"}
        stopped = action_runner(project, profile, scope, "stop")
        if type(stopped) is not dict or stopped.get("state") not in ("stopped", "pending"):
            return {"state": "pending", "available": False, "reason": "graceful_stop_unconfirmed"}
        if kind == "private":
            try:
                marker_path = Path(scope["root"]) / "worker-private.stop"
                if stopped.get("state") != "pending" or not marker_path.is_file() or marker_path.is_symlink():
                    return {"state": "pending", "available": False, "reason": "stop_ownership_unverified"}
                private_marker = hashlib.sha256(marker_path.read_bytes()).hexdigest()
            except OSError:
                return {"state": "pending", "available": False, "reason": "stop_ownership_unverified"}
        deadline = time.monotonic() + max(0.0, min(float(wait_seconds), 30.0))
        stopped_status = None
        while True:
            stopped_status = status_reader(project, profile, scope)
            if type(stopped_status) is dict and stopped_status.get("active") is False:
                break
            if time.monotonic() >= deadline:
                break
            sleep(max(0.01, min(float(poll_seconds), 1.0)))
        if type(stopped_status) is not dict or stopped_status.get("active") is not False:
            return {"state": "pending", "available": False, "reason": "graceful_stop_pending"}
        if kind == "group":
            stop_revision = _control_revision(stopped_status)
            if stop_revision is None or stop_revision != original_revision + 1:
                return {"state": "pending", "available": False, "reason": "stop_ownership_unverified"}
        else:
            markers = stopped_status.get("markers") if type(stopped_status) is dict else None
            if type(markers) is not dict or markers.get("temporaryStop") is not True or markers.get("userStop") is True:
                return {"state": "pending", "available": False, "reason": "stop_ownership_unverified"}
            try:
                if hashlib.sha256(marker_path.read_bytes()).hexdigest() != private_marker:
                    return {"state": "pending", "available": False, "reason": "stop_ownership_lost"}
            except OSError:
                return {"state": "pending", "available": False, "reason": "stop_ownership_lost"}
        block = _activity_reason(stopped_status)
        if block and block not in ("service_active",):
            return {"state": "pending", "available": False, "reason": block}
    else:
        stopped_status = before
        stop_revision = original_revision

    # Recheck immediately before writing. A newly added hold or work item wins.
    current = status_reader(project, profile, scope)
    if type(current) is not dict or (was_online and current.get("active") is not False):
        return {"state": "pending", "available": False, "reason": "state_changed_before_write"}
    if not was_online and current.get("state") != before.get("state"):
        return {"state": "pending", "available": False, "reason": "user_control_changed_before_write"}
    if kind == "group" and _control_revision(current) != stop_revision:
        return {"state": "pending", "available": False, "reason": "control_changed_before_write"}
    if kind == "private" and was_online:
        markers = current.get("markers") if type(current) is dict else None
        try:
            marker_matches = hashlib.sha256(marker_path.read_bytes()).hexdigest() == private_marker
        except OSError:
            marker_matches = False
        if type(markers) is not dict or markers.get("temporaryStop") is not True or markers.get("userStop") is True or not marker_matches:
            return {"state": "pending", "available": False, "reason": "stop_ownership_lost"}
    elif kind == "private":
        prior_markers = before.get("markers")
        current_markers = current.get("markers")
        if type(prior_markers) is not dict or type(current_markers) is not dict or current_markers != prior_markers:
            return {"state": "pending", "available": False, "reason": "user_control_changed_before_write"}
    block = _activity_reason(current)
    if block and block not in ("service_active",):
        return {"state": "pending", "available": False, "reason": block}
    try:
        wrote = write()
        if wrote is False:
            raise RuntimeError("write_base_mismatch")
    except Exception as exc:
        # Restore only the service we stopped. Group restoration requires the
        # exact stop revision; a later user pause/stop permanently wins this CAS.
        restored = False
        if was_online and kind == "group":
            latest = status_reader(project, profile, scope)
            if type(latest) is dict and _control_revision(latest) == stop_revision and latest.get("active") is False:
                resumed = action_runner(project, profile, scope, "resume")
                if type(resumed) is dict and resumed.get("state") in ("online", "pending", "paused"):
                    action_runner(project, profile, scope, "start")
                    restored = True
        elif was_online and kind == "private":
            latest = status_reader(project, profile, scope)
            latest_markers = latest.get("markers") if type(latest) is dict else None
            try:
                marker_matches = hashlib.sha256(marker_path.read_bytes()).hexdigest() == private_marker
            except OSError:
                marker_matches = False
            if (type(latest_markers) is dict and latest_markers.get("temporaryStop") is True
                    and latest_markers.get("userStop") is not True and marker_matches):
                resumed = action_runner(project, profile, scope, "resume")
                if type(resumed) is dict and resumed.get("state") in ("online", "pending"):
                    action_runner(project, profile, scope, "start")
                    restored = True
        return {"state": "unavailable", "available": False,
                "reason": "write_failed_restored" if restored else "write_failed_service_held"}

    if not was_online:
        return {"state": "pending", "available": True,
                "reason": "saved_while_stopped" if before.get("state") == "stopped" else "saved_while_paused"}
    if kind == "private":
        latest = status_reader(project, profile, scope)
        latest_markers = latest.get("markers") if type(latest) is dict else None
        try:
            marker_matches = hashlib.sha256(marker_path.read_bytes()).hexdigest() == private_marker
        except OSError:
            marker_matches = False
        if (type(latest_markers) is not dict or latest_markers.get("temporaryStop") is not True
                or latest_markers.get("userStop") is True or not marker_matches):
            return {"state": "pending", "available": True, "reason": "saved_user_control_changed"}
        resumed = action_runner(project, profile, scope, "resume")
        if type(resumed) is dict and resumed.get("state") in ("online", "pending"):
            started = action_runner(project, profile, scope, "start")
            if type(started) is dict and started.get("state") in ("online", "pending"):
                return _wait_until_ready(status_reader, project, profile, scope, kind,
                                         wait_seconds, poll_seconds, sleep)
        return {"state": "pending", "available": True, "reason": "saved_restart_pending"}
    latest = status_reader(project, profile, scope)
    if type(latest) is not dict or _control_revision(latest) != stop_revision or latest.get("active") is not False:
        return {"state": "pending", "available": True, "reason": "saved_user_control_changed"}
    resumed = action_runner(project, profile, scope, "resume")
    if type(resumed) is not dict or resumed.get("state") not in ("online", "pending", "paused"):
        return {"state": "pending", "available": True, "reason": "saved_restart_pending"}
    started = action_runner(project, profile, scope, "start")
    if type(started) is not dict or started.get("state") not in ("online", "pending"):
        return {"state": "pending", "available": True, "reason": "saved_restart_pending"}
    return _wait_until_ready(status_reader, project, profile, scope, kind,
                             wait_seconds, poll_seconds, sleep)

