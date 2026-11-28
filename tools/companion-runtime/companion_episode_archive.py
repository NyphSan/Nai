"""Ledger-sealed native archive for one source episode."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess

THREAD_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
HASH = re.compile(r"^[a-f0-9]{64}$")
PACKAGE_DIR = Path(__file__).resolve().parent
EXHAUSTED_GENERATIONS = 2
PROTECTED_THREADS = {"1fea43c5-3f78-5dc6-9a44-0de8fbca288e"}
JOB_FIELDS = {"key", "identity", "session_id", "group_id", "bot_qq", "agent_task_ref", "agent_run_id",
              "input_sha256", "status", "reason", "attempt_exhausted", "generation_attempts",
              "actor_protocol", "turn_closed", "actor_actions", "receipt_id"}


def _append_event(db, run_id: str, event_type: str, metadata: dict) -> None:
    safe = json.dumps(metadata, separators=(",", ":"), ensure_ascii=True)
    prior = db.execute("SELECT event_type,metadata_json FROM visible_agent_events WHERE run_id=? ORDER BY seq DESC LIMIT 1",
                       (run_id,)).fetchone()
    if prior and prior[0] == event_type and prior[1] == safe:
        return
    seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM visible_agent_events WHERE run_id=?", (run_id,)).fetchone()[0]
    db.execute("INSERT INTO visible_agent_events VALUES(?,?,?,?,?)",
               (run_id, seq, event_type, datetime.now(timezone.utc).isoformat(), safe))


def _record_pending_event(db, run_id: str, code: str) -> None:
    """Keep the latest same-code pending event as a bounded retry marker."""
    now = datetime.now(timezone.utc).isoformat()
    prior = db.execute(
        "SELECT seq,at,metadata_json FROM visible_agent_events WHERE run_id=? AND event_type='archive.pending' "
        "ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()
    if prior:
        try:
            metadata = json.loads(prior["metadata_json"] if isinstance(prior, sqlite3.Row) else prior[2])
        except (TypeError, ValueError):
            metadata = None
        if isinstance(metadata, dict) and metadata.get("status") == "pending" and metadata.get("code") == code:
            attempts = metadata.get("attempt_count", 1)
            if type(attempts) is not int or attempts < 1:
                attempts = 1
            first_attempt = metadata.get("first_attempt_at")
            if not isinstance(first_attempt, str):
                first_attempt = prior["at"] if isinstance(prior, sqlite3.Row) else prior[1]
            updated = json.dumps({"status": "pending", "code": code, "first_attempt_at": first_attempt,
                                  "attempt_count": attempts + 1,
                                  "last_attempt_at": now}, separators=(",", ":"), ensure_ascii=True)
            seq = prior["seq"] if isinstance(prior, sqlite3.Row) else prior[0]
            db.execute("UPDATE visible_agent_events SET at=?,metadata_json=? WHERE run_id=? AND seq=?",
                       (now, updated, run_id, seq))
            return
    _append_event(db, run_id, "archive.pending",
                  {"status": "pending", "code": code, "first_attempt_at": now,
                   "attempt_count": 1, "last_attempt_at": now})


def _binding(runtime, supplied: dict | None, created_at: str, *, allow_config_rotation: bool = False) -> dict | None:
    # Mirror characterConnectionFile(): admitted peer roots inherit the one
    # profile binding from an ancestor, but never escape the authorized profile.
    from companion_visible_agent import DEFAULT_PROFILE_ROOT
    root = runtime.profile_root.resolve(strict=True)
    boundary = (runtime.profile_root if runtime.fixture else DEFAULT_PROFILE_ROOT).resolve(strict=True)
    if not (root == boundary or root.is_relative_to(boundary)):
        return None
    file = None
    directory = root
    for _ in range(12):
        candidate = directory / "character-execution.json"
        if candidate.exists():
            file = candidate
            break
        if directory == boundary or directory.parent == directory:
            break
        directory = directory.parent
    if file is None or file.is_symlink() or not file.is_file() or file.stat().st_size > 16384:
        return None
    created = datetime.fromisoformat(created_at.replace("Z", "+00:00")).timestamp()
    # A durable episode.sealed event can outlive a profile configuration
    # rotation. Only that sealed recovery path may use the current validated
    # binding; an unsealed run must still prove the binding predates creation.
    if not allow_config_rotation and file.stat().st_mtime > created:
        return None
    config = json.loads(file.read_text(encoding="utf-8"))
    actual = {"node_path": config.get("node_path"), "descriptor_path": config.get("descriptor_path")}
    if supplied is not None and (not isinstance(supplied, dict) or set(supplied) != set(actual)
                                 or supplied != actual):
        return None
    if not isinstance(actual["node_path"], str) or not isinstance(actual["descriptor_path"], str):
        return None
    node = actual["node_path"]
    descriptor = Path(actual["descriptor_path"])
    worker_root = (file.parent / "qq-worker-state").resolve(strict=True)
    if (not isinstance(node, str) or not Path(node).is_file() or Path(node).is_symlink()
            or descriptor.is_symlink() or descriptor.resolve(strict=True) != descriptor.absolute()
            or not descriptor.is_relative_to(worker_root)):
        return None
    return actual


def _native_archive(runtime, thread_id: str, binding: dict) -> bool:
    if runtime.fixture:
        return False
    result = subprocess.run([binding["node_path"], str(PACKAGE_DIR / "desktop-transport" / "archive_source_thread.mjs"),
                             binding["descriptor_path"], thread_id], cwd=PACKAGE_DIR, capture_output=True,
                           text=True, encoding="utf-8", timeout=20, check=False,
                           creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0))
    if result.returncode != 0 or len(result.stdout) > 2048:
        return False
    try:
        return json.loads(result.stdout) == {"status": "archived", "thread_id": thread_id}
    except (TypeError, ValueError):
        return False


def _task_result_terminal(runtime, row, actions, ledger_db=None) -> tuple[bool, str | None, str | None]:
    """Read the original deferred-task terminal receipt, not the result prose."""
    task_ref = row["task_ref"]
    task_id = task_ref[5:]
    path = (runtime._deferred_path if runtime.surface == "group"
            else runtime.runtime_root / "qq-worker-state" / "deferred-tasks.sqlite")
    if not path or path.is_symlink() or not path.is_file():
        return False, None, "task_result_ledger_unavailable"
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            cols = {row[1] for row in db.execute("PRAGMA table_info(deferred_tasks)").fetchall()}
            names = ("task_id", "session_id", "status", "receipt_state", "result_id", "result_hash",
                     "consumption_state", "conversation_kind", "conversation_id", "bot_id", "delivery_id", "receipt_id")
            if not set(names).issubset(cols):
                return False, None, "task_result_schema_unavailable"
            task = db.execute("SELECT " + ",".join(names) + " FROM deferred_tasks WHERE task_id=?", (task_id,)).fetchone()
        identity = runtime._group_identity or {} if runtime.surface == "group" else runtime._private_identity or {}
        session = identity.get("session_id") or runtime.source_session
        if not session:
            return False, task[5] if task and isinstance(task[5], str) and HASH.fullmatch(task[5]) else None, "task_result_identity_unavailable"
        conversation = identity.get("group_id") if runtime.surface == "group" else identity.get("peer_id")
        bot = identity.get("bot_qq") if runtime.surface == "group" else identity.get("bot_id")
        expected_kind = "group" if runtime.surface == "group" else "private"
        if (not task or task[0] != task_id or task[1] != session or task[7] != expected_kind
                or task[8] != conversation or task[9] != bot or task[6] != "consumed"
                or task[2] not in {"ready", "delivered", "unknown", "failed", "cancelled"}
                or task[3] not in {"SUCCEEDED", "REJECTED", "SILENT"}
                or not task[4] or not isinstance(task[5], str) or not HASH.fullmatch(task[5])
                or not task[10] or (task[3] == "SUCCEEDED" and task[11] is not None
                                    and (not isinstance(task[11], str) or not task[11].strip()))):
            return False, task[5] if task and isinstance(task[5], str) and HASH.fullmatch(task[5]) else None, "task_result_not_sealed"
        expected = {"SUCCEEDED": ("send_accepted", "reply", "accepted"),
                    "REJECTED": ("send_rejected", "reply", "refused"),
                    "SILENT": ("silent", "close", "silent")}[task[3]]
        matches = [action for action in actions if (action["kind"], action["status"]) == expected[1:]
                   and action["turn_closed"] == 1]
        receipt_matches = (task[3] != "SUCCEEDED" or any(
            action["receipt_id"] is None if task[11] is None else str(action["receipt_id"]) == str(task[11])
            for action in matches))
        if row["delivery_status"] != expected[0]:
            return False, task[5], "task_result_action_receipt_missing"
        if actions:
            # When the lifecycle action ledger exists, retain the exact action and
            # remote-receipt binding. An aggregate DeferredTaskStore receipt must
            # not mask a conflicting or incomplete action row.
            if not matches or not receipt_matches:
                return False, task[5], "task_result_action_receipt_missing"
        else:
            # The result consumer can intentionally persist only the final aggregate
            # receipt when the callback's per-action id is unavailable. Bind that
            # exception back to this exact source/run/route through the delivery row.
            if (ledger_db is None or not row.get("route")
                    or row.get("request_id") != f"source:{task_ref}"):
                return False, task[5], "task_result_action_receipt_missing"
            try:
                delivered = ledger_db.execute(
                    "SELECT source,stage,run_id FROM visible_agent_delivery WHERE route=? AND task_ref=?",
                    (row["route"], task_ref)).fetchone()
            except sqlite3.Error:
                delivered = None
            expected_source = "qq_private" if runtime.surface == "owner" else "qq_group"
            if (not delivered or delivered["source"] != expected_source
                    or delivered["stage"] != expected[0] or delivered["run_id"] != row["run_id"]
                    or row["source"] != expected_source or row["task_ref"] != task_ref):
                return False, task[5], "task_result_action_receipt_missing"
        return True, task[5], "task_result_terminal_receipt"
    except (sqlite3.Error, OSError, ValueError):
        return False, None, "task_result_ledger_unavailable"


def _mood_terminal(runtime, row, run_id, actions):
    identity = runtime._private_identity or {}
    fields = [identity.get(k) for k in ("session_id", "peer_id", "bot_id")]
    if runtime.surface != "owner" or not all(isinstance(v, str) and v for v in fields):
        return None
    event_id = "mood-dice:" + row["task_ref"][5:]
    path = runtime.runtime_root / "qq-worker-state" / "companion-events.sqlite"
    if not path.is_file() or path.resolve() != path.absolute():
        return None
    scopes = ("private:" + ":".join(fields), "private-internal:" + ":".join(fields))
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
        event = None
        for scope in scopes:
            candidate = db.execute("SELECT run_id,state,execution_state,send_state,receipt_id FROM companion_event_fifo "
                                   "WHERE scope=? AND event_id=? AND kind='mood_wake'",
                                   (scope, event_id)).fetchone()
            if candidate and candidate[0] == run_id:
                event = candidate
                break
    if event is None:
        return None
    if (event[:3] != (run_id, "settled", "completed") or any(a["status"] in {"attempting", "unknown"} for a in actions)
            or not ((event[3] == "not_started" and row["status"] == "silent" and row["delivery_status"] in {"not_sent", "silent"})
                    or (event[3] == "accepted" and event[4] and row["status"] == "completed"
                        and row["delivery_status"] in {"not_sent", "send_accepted"}))):
        return False, None, "mood_wake_not_sealed"
    proof = hashlib.sha256(json.dumps([fields, event_id, event], separators=(",", ":")).encode()).hexdigest()
    return True, proof, "mood_wake_terminal_receipt"


def _private_compacted_reply(runtime, row, run_id, task_ref, actions, ledger_db):
    peer = (runtime._private_identity or {}).get("peer_id")
    if (not isinstance(peer, str) or not peer or actions
            or not re.fullmatch(r"[pn][0-9a-z]+", task_ref)
            or row["status"] != "completed" or row["delivery_status"] != "send_accepted"):
        return False
    delivery = ledger_db.execute(
        "SELECT source,stage,run_id FROM visible_agent_delivery WHERE route=? AND task_ref=?",
        ("owner", task_ref)).fetchone()
    if delivery is None or tuple(delivery) != ("qq_private", "send_accepted", run_id):
        return False
    event_id = f"qq-reply-{task_ref}"
    path = runtime.runtime_root / "qq-state" / f"{event_id}.json"
    if not path.is_file() or path.resolve() != path.absolute() or path.stat().st_size > 8192:
        return False
    receipt = json.loads(path.read_text(encoding="utf-8"))
    return (isinstance(receipt, dict) and receipt.get("event_id") == event_id
            and receipt.get("target") == peer and receipt.get("status") == "accepted"
            and receipt.get("send_state") == "accepted"
            and type(receipt.get("message_id")) is int and receipt["message_id"] != 0)


def _legacy_source_terminal(runtime, row, run_id, job, actions, ledger_db) -> bool:
    task_ref = row["task_ref"]
    if (ledger_db is None or actions or job.get("actor_protocol") not in {None, 1}
            or job.get("actor_actions") or row.get("request_id") != f"source:{task_ref}"):
        return False
    if runtime.surface == "group":
        identity = runtime._group_identity or {}
        scope_fields = (identity.get("session_id"), identity.get("group_id"), identity.get("bot_qq"))
        source, scope_kind = "qq_group", "group"
    else:
        identity = runtime._private_identity or {}
        scope_fields = (identity.get("session_id"), identity.get("peer_id"), identity.get("bot_id"))
        source, scope_kind = "qq_private", "private"
    if runtime.surface == "group" and job.get("status") == "accepted":
        stage = "send_accepted"
        execution, send = "completed", "accepted"
        receipt = job.get("receipt_id")
        if not isinstance(receipt, str) or not re.fullmatch(r"-?[1-9][0-9]*", receipt):
            return False
    else:
        stage = "silent"
        execution, send, receipt = "silent", "not_started", None
        if job.get("status") != "silent" or job.get("receipt_id") is not None:
            return False
    if (row["status"] != execution or row["delivery_status"] != stage
            or not all(isinstance(value, str) and value for value in scope_fields)):
        return False
    delivery = ledger_db.execute(
        "SELECT source,stage,run_id FROM visible_agent_delivery WHERE route=? AND task_ref=?",
        (row["route"], task_ref)).fetchone()
    if delivery is None or tuple(delivery) != (source, stage, run_id):
        return False
    profile = runtime.profile_root
    if runtime.surface == "owner" and profile.parent.name == "private-routes":
        profile = profile.parent.parent
    fifo = profile / "qq-worker-state" / "companion-events.sqlite"
    if not fifo.is_file() or fifo.resolve() != fifo.absolute():
        return False
    event_id = f"qq:{task_ref}"
    scope = ":".join((scope_kind, *scope_fields))
    with closing(sqlite3.connect(fifo.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
        events = db.execute(
            "SELECT execution_state,send_state,receipt_id FROM companion_event_fifo "
            "WHERE scope=? AND source_ref=? AND run_id=? AND kind='qq_message' AND state='settled' "
            "AND event_id IN (?,?)", (scope, task_ref, run_id, event_id, f"{event_id}:retry1")).fetchall()
    return events == [(execution, send, receipt)]


def _source_job_terminal(runtime, row, run_id: str, actions, ledger_db=None) -> tuple[bool, str | None, str | None]:
    task_ref = row["task_ref"]
    if isinstance(task_ref, str) and task_ref.startswith("task."):
        if THREAD_ID.fullmatch(task_ref[5:]):
            mood = _mood_terminal(runtime, row, run_id, actions)
            if mood is not None:
                return mood
        return _task_result_terminal(runtime, row, actions, ledger_db)
    from stat import S_ISREG
    if runtime.surface == "owner":
        path = runtime.runtime_root / "qq-worker-state" / "events" / f"{task_ref}.json"
    else:
        identity = runtime._group_identity or {}
        path = runtime.runtime_root / "qq-group-worker-state" / identity.get("identity", "") / f"{task_ref}.json"
    job = None
    try:
        if runtime.surface == "group":
            identity = runtime._group_identity or {}
            if not re.fullmatch(r"[a-f0-9]{64}", str(identity.get("identity", ""))):
                return False, None, "source_job_binding_unavailable"
            terminal_path = (runtime.runtime_root / "qq-group-worker-state" / f"terminal-{identity.get('identity', '')}.sqlite")
            if not identity or terminal_path.is_symlink() or not terminal_path.is_file():
                raise OSError("group_terminal_ledger_unavailable")
            with closing(sqlite3.connect(terminal_path.as_uri() + "?mode=ro", uri=True)) as terminal_db:
                terminal_db.row_factory = sqlite3.Row
                meta = terminal_db.execute("SELECT value FROM terminal_meta WHERE key='identity'").fetchone()
                saved = terminal_db.execute("SELECT input_hash,status,job_json FROM terminal_events WHERE key=?", (task_ref,)).fetchone()
            if meta and meta["value"] == identity.get("identity") and saved:
                raw = json.loads(saved["job_json"])
                if (isinstance(raw, dict) and raw.get("identity") == identity.get("identity")
                        and raw.get("key") == task_ref and raw.get("status") == saved["status"]
                        and raw.get("input_sha256") == saved["input_hash"]):
                    job = {key: raw[key] for key in JOB_FIELDS if key in raw}
                    job["status"] = saved["status"]
                    job["input_sha256"] = saved["input_hash"]
            # Bounded group terminal compaction retains the exhausted source job
            # file under its identity directory. Use it only when it still proves
            # the pre-existing exhausted-pending shape; never substitute a mutable
            # event file for a terminal result.
            if job is None and identity and path.parent.name == identity.get("identity"):
                state_path = runtime.runtime_root / "qq-group-worker-state"
                if state_path.is_symlink():
                    raise OSError("group_source_root_invalid")
                state_root = state_path.resolve(strict=True)
                if (path.parent.is_symlink()
                        or path.parent.resolve(strict=True) != (state_root / identity["identity"]).resolve(strict=True)
                        or path.is_symlink()):
                    raise OSError("group_source_path_invalid")
                info = path.lstat()
                if S_ISREG(info.st_mode) and info.st_size <= 131072:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if (isinstance(raw, dict) and raw.get("key") == task_ref
                            and raw.get("agent_task_ref") == task_ref
                            and raw.get("status") == "pending"
                            and raw.get("reason") in {"generation_interrupted", "actor_turn_incomplete", "actor_no_action"}
                            and raw.get("attempt_exhausted") is True
                            and type(raw.get("generation_attempts")) is int
                            and raw["generation_attempts"] >= EXHAUSTED_GENERATIONS):
                        job = {key: raw[key] for key in JOB_FIELDS if key in raw}
        else:
            accepted = None
            if ledger_db is not None:
                try:
                    accepted = ledger_db.execute(
                        "SELECT input_sha256,thread_id,receipt_json IS NULL AS compacted_reply,"
                        "json_extract(receipt_json,'$.schema') AS receipt_schema "
                        "FROM accepted_events WHERE key=?", (task_ref,)).fetchone()
                except sqlite3.Error:
                    accepted = None
            if accepted is not None:
                expected_session = (runtime._private_identity or {}).get("session_id") or runtime.source_session
                if (accepted["thread_id"] != expected_session or not isinstance(accepted["input_sha256"], str)
                        or not HASH.fullmatch(accepted["input_sha256"])
                        or row.get("request_id") != f"source:{task_ref}"):
                    return False, None, "source_job_binding_unavailable"
                if accepted["compacted_reply"]:
                    if _private_compacted_reply(runtime, row, run_id, task_ref, actions, ledger_db):
                        return True, accepted["input_sha256"], "private_compacted_transport_receipt"
                    return False, accepted["input_sha256"], "source_action_receipt_missing"
                if accepted["receipt_schema"] != "companion_private_receipt_v2":
                    return False, None, "source_job_binding_unavailable"
                metadata = runtime._source_actions(ledger_db, task_ref, run_id)
                if metadata is None or metadata[0] is not True:
                    return False, accepted["input_sha256"], "source_action_receipt_missing"
                source_actions = {item["action_id"]: item for item in metadata[1]}
                for action in actions:
                    source_action = source_actions.get(action["action_id"])
                    if (not source_action or source_action["kind"] != action["kind"]
                            or source_action["status"] != action["status"]
                            or source_action["receipt_id"] != (str(action["receipt_id"]) if action["receipt_id"] is not None else None)):
                        return False, accepted["input_sha256"], "source_action_receipt_conflict"
                terminal_actions = {"send_accepted": {("reply", "accepted")},
                                    "send_rejected": {("reply", "refused")},
                                    "silent": {("close", "silent")}}
                if (not actions and row["status"] == "completed" and row["delivery_status"] == "not_sent"
                        and sum(a["kind"] == "reply" and a["status"] == "accepted"
                                for a in metadata[1]) == 1
                        and not any(a["status"] in {"attempting", "unknown"} for a in metadata[1])):
                    return True, accepted["input_sha256"], "private_source_terminal_receipt"
                if row["delivery_status"] not in terminal_actions or not any(
                        (item["kind"], item["status"]) in terminal_actions[row["delivery_status"]]
                        for item in metadata[1]):
                    return False, accepted["input_sha256"], "source_action_receipt_missing"
                if not actions:
                    delivered = ledger_db.execute(
                        "SELECT source,stage,run_id FROM visible_agent_delivery WHERE route=? AND task_ref=?",
                        (row["route"], task_ref)).fetchone()
                    if (not delivered or delivered["source"] != "qq_private"
                            or delivered["stage"] != row["delivery_status"] or delivered["run_id"] != run_id):
                        return False, accepted["input_sha256"], "source_action_receipt_missing"
                    return True, accepted["input_sha256"], "accepted_event_terminal_receipt"
                return True, accepted["input_sha256"], "worker_terminal_receipt"
            info = path.lstat()
            if not path.parent.is_symlink() and S_ISREG(info.st_mode) and not path.is_symlink() and info.st_size <= 131072:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    job = {key: raw[key] for key in JOB_FIELDS if key in raw}
    except (OSError, ValueError):
        job = None
    if (not job or job.get("key") != task_ref or job.get("agent_task_ref") != task_ref
            or job.get("agent_run_id") != run_id or not isinstance(job.get("input_sha256"), str)
            or not HASH.fullmatch(job["input_sha256"])):
        return False, None, "source_job_binding_unavailable"
    if runtime.surface == "group":
        identity = runtime._group_identity or {}
        if any(job.get(k) != identity.get(k) for k in ("identity", "session_id", "group_id", "bot_qq")):
            return False, job["input_sha256"], "source_job_identity_conflict"
    elif (not (runtime._private_identity or {}).get("session_id") and not runtime.source_session) or job.get("session_id") not in {None, (runtime._private_identity or {}).get("session_id", runtime.source_session)}:
        return False, job["input_sha256"], "source_job_identity_conflict"

    # An exhausted worker job is terminal only when its bounded retry counter,
    # task/run/hash binding and original pending state all agree.
    exhausted = (job.get("status") == "pending" and job.get("reason") in
                 {"generation_interrupted", "actor_turn_incomplete", "actor_no_action"}
                 and job.get("attempt_exhausted") is True
                 and type(job.get("generation_attempts")) is int
                 and job["generation_attempts"] >= EXHAUSTED_GENERATIONS)
    if exhausted:
        if any(action["status"] == "attempting" for action in actions):
            return False, job["input_sha256"], "source_action_unresolved"
        return True, job["input_sha256"], "worker_job_exhausted"

    terminal = {"accepted": "send_accepted", "refused": "send_rejected", "silent": "silent"}
    expected = terminal.get(job.get("status"))
    if (runtime.surface == "owner" and not actions and row["status"] == "silent" and row["delivery_status"] == "not_sent"
            and job.get("status") == "silent" and job.get("turn_closed") is True
            and isinstance(job.get("actor_actions"), list)
            and any(isinstance(a, dict) and a.get("kind") == "close" and a.get("status") == "silent" for a in job["actor_actions"])
            and not any(not isinstance(a, dict) or a.get("status") in {"attempting", "unknown"}
                        or a.get("kind") == "reply" for a in job["actor_actions"])):
        return True, job["input_sha256"], "private_source_terminal_receipt"
    if expected is None or row["delivery_status"] != expected:
        return False, job["input_sha256"], "source_job_not_terminal"
    if isinstance(job.get("actor_actions"), list):
        source_actions = {item.get("action_id"): item for item in job["actor_actions"] if isinstance(item, dict)}
        for action in actions:
            source = source_actions.get(action["action_id"])
            if (not source or source.get("kind") != action["kind"] or source.get("status") != action["status"]
                    or str(source.get("receipt_id")) != str(action["receipt_id"])):
                return False, job["input_sha256"], "source_action_receipt_conflict"
    stages = {"send_accepted": {("reply", "accepted")}, "send_rejected": {("reply", "refused")},
              "silent": {("close", "silent")}}
    observed = {(action["kind"], action["status"]) for action in actions if action["turn_closed"] == 1}
    if not observed.intersection(stages[expected]):
        if _legacy_source_terminal(runtime, row, run_id, job, actions, ledger_db):
            return True, job["input_sha256"], "legacy_source_terminal_receipt"
        return False, job["input_sha256"], "source_action_receipt_missing"
    return True, job["input_sha256"], "worker_terminal_receipt"


def _result_stage_actions(row, actions) -> bool:
    expected = {"send_accepted": {("reply", "accepted")}, "send_rejected": {("reply", "refused")},
                "silent": {("close", "silent")}}
    stages = expected.get(row["delivery_status"])
    return bool(stages and any((a["kind"], a["status"]) in stages and a["turn_closed"] == 1 for a in actions))


def archive_source_episode(runtime, run_id: str, execution_binding: dict | None = None) -> dict[str, str]:
    if runtime.read_only:
        return {"status": "refused", "code": "read_only_runtime"}
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", run_id):
        return {"status": "refused", "code": "run_id_invalid"}
    from companion_visible_agent import _native_turn_finished, _source_process_gone
    source = "qq_private" if runtime.surface == "owner" else "qq_group"
    code = "source_not_sealed"
    try:
        with closing(runtime._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM visible_agent_runs WHERE run_id=? AND route=?", (run_id, runtime.bound_route)).fetchone()
            if (not row or row["source"] != source or row["scope_version"] != "gptniang-visible-v1:episode"
                    or row["native_requested"] != 1 or row["native_visible"] != 1
                    or not THREAD_ID.fullmatch(row["thread_id"] or "") or row["thread_id"] in PROTECTED_THREADS):
                db.rollback()
                return {"status": "refused", "code": "episode_binding_invalid"}
            row = dict(row)
            if row["delivery_status"] == "send_unknown" or db.execute(
                    "SELECT 1 FROM visible_agent_actions WHERE run_id=? AND route=? "
                    "AND kind='reply' AND status IN ('attempting','unknown') LIMIT 1",
                    (run_id, row["route"])).fetchone():
                _record_pending_event(db, run_id, "delivery_unresolved")
                db.commit()
                return {"status": "archive_pending", "code": "delivery_unresolved"}
            if db.execute("SELECT 1 FROM visible_agent_events WHERE run_id=? AND event_type='archive.completed' LIMIT 1", (run_id,)).fetchone():
                db.rollback()
                return {"status": "archived"}
            seal = db.execute("SELECT metadata_json FROM visible_agent_events WHERE run_id=? AND event_type='episode.sealed' ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()
            if seal:
                try:
                    prior = json.loads(seal["metadata_json"])
                    if isinstance(prior, dict) and prior.get("outcome") == "send_unknown":
                        seal = None
                except (TypeError, ValueError):
                    pass
            # Never let a stale seal authorize archiving a run that is currently
            # queued/running. The native adapter independently requires the
            # exact thread to be idle or notLoaded before issuing archive.
            if row["status"] in {"queued", "running"} or db.execute(
                    "SELECT 1 FROM visible_agent_runs WHERE thread_id=? AND run_id<>? AND status IN ('queued','running') LIMIT 1",
                    (row["thread_id"], run_id)).fetchone():
                code = "foreground_active"
            elif seal:
                # Seal is the atomic proof that lifecycle finalization already
                # happened. Rollout metadata may have been rotated since then;
                # accept only the current authenticated binding after validating
                # the original run/thread/task/hash guards above and below.
                try:
                    sealed = json.loads(seal["metadata_json"])
                except (TypeError, ValueError):
                    sealed = None
                if (not isinstance(sealed, dict) or sealed.get("source_ref") != row["task_ref"]
                        or not isinstance(sealed.get("source_hash"), str) or not HASH.fullmatch(sealed["source_hash"])):
                    code = "episode_seal_binding_invalid"
                else:
                    binding = _binding(runtime, execution_binding, row["created_at"], allow_config_rotation=True)
                    if binding is None:
                        code = "execution_binding_invalid"
                    else:
                        db.commit()
                        db.close()
                        native_archived = runtime._native_thread_archived(row["thread_id"])
                        if native_archived is True:
                            _record_archive_completion(runtime, run_id)
                            return {"status": "archived"}
                        archived = False
                        try:
                            archived = _native_archive(runtime, row["thread_id"], binding)
                        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
                            archived = False
                        # Native readback is authoritative after an interrupted RPC
                        # or ledger write; unknown/notLoaded is never success.
                        native_archived = runtime._native_thread_archived(row["thread_id"])
                        if archived or native_archived is True:
                            _record_archive_completion(runtime, run_id)
                            return {"status": "archived"}
                        _record_archive_pending(runtime, run_id, "native_archive_unconfirmed")
                        return {"status": "archive_pending", "code": "native_archive_unconfirmed"}
            else:
                binding = _binding(runtime, execution_binding, row["created_at"])
                if binding is None:
                    code = "execution_binding_invalid"
                else:
                    actions = db.execute("SELECT action_id,kind,status,receipt_id,turn_closed FROM visible_agent_actions WHERE route=? AND task_ref=? AND run_id=?",
                                         (runtime.bound_route, row["task_ref"], run_id)).fetchall()
                    terminal, source_hash, evidence = _source_job_terminal(runtime, row, run_id, actions, db)
                    stage_terminal = row["delivery_status"] in {"send_accepted", "send_rejected", "silent"}
                    failure_terminal = evidence == "worker_job_exhausted"
                    aggregate_receipt = evidence in {"task_result_terminal_receipt", "accepted_event_terminal_receipt",
                                                     "mood_wake_terminal_receipt", "private_source_terminal_receipt",
                                                     "private_compacted_transport_receipt", "legacy_source_terminal_receipt"}
                    terminal = terminal and ((stage_terminal and _result_stage_actions(row, actions))
                                             or failure_terminal or aggregate_receipt)
                    if not terminal:
                        code = evidence or "source_not_sealed"
                    elif not _native_turn_finished(row["thread_id"]) or not _source_process_gone(row["cli_pid"], row["updated_at"]):
                        code = "native_end_unproven"
                    else:
                        _append_event(db, run_id, "episode.sealed", {
                            "outcome": "failed" if failure_terminal else row["delivery_status"],
                            "source_ref": row["task_ref"], "source_hash": source_hash,
                            "evidence": evidence,
                        })
                        db.commit()
                        db.close()
                        archived = False
                        try:
                            archived = _native_archive(runtime, row["thread_id"], binding)
                        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
                            archived = False
                        native_archived = runtime._native_thread_archived(row["thread_id"])
                        if archived or native_archived is True:
                            _record_archive_completion(runtime, run_id)
                            return {"status": "archived"}
                        _record_archive_pending(runtime, run_id, "native_archive_unconfirmed")
                        return {"status": "archive_pending", "code": "native_archive_unconfirmed"}
            _record_pending_event(db, run_id, code)
            db.commit()
            return {"status": "archive_pending", "code": code}
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError):
        return {"status": "archive_pending", "code": "ledger_unavailable"}


def _record_archive_completion(runtime, run_id: str) -> None:
    with closing(runtime._connect()) as audit:
        audit.execute("BEGIN IMMEDIATE")
        _append_event(audit, run_id, "archive.completed", {"status": "archived"})
        audit.commit()


def _record_archive_pending(runtime, run_id: str, code: str) -> None:
    with closing(runtime._connect()) as audit:
        audit.execute("BEGIN IMMEDIATE")
        _record_pending_event(audit, run_id, code)
        audit.commit()
