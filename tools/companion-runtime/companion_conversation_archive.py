"""Bounded, ledger-sealed native archive for an expired 24-hour source session."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import re
import sqlite3
import subprocess

import companion_episode_archive as episode_archive
from companion_conversation_session import SESSION_SCOPE, session_is_sealed, session_window
from companion_visible_agent import _native_turn_finished, _source_process_gone

THREAD_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
PROTECTED_THREADS = episode_archive.PROTECTED_THREADS
MAX_COHORT_RUNS = 10000


def _source_for_runtime(runtime) -> str:
    return "qq_private" if runtime.surface == "owner" else "qq_group"


def _now_utc(now: datetime | None) -> datetime:
    value = now or datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("archive_clock_must_be_aware")
    return value.astimezone(timezone.utc)


def _parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _snapshot(rows: list[dict]) -> tuple[str, list[str]]:
    ordered = sorted(rows, key=lambda row: row["run_id"])
    fields = ("run_id", "source", "route", "scope_version", "thread_id", "task_ref", "request_id",
              "created_at", "status", "delivery_status", "native_requested", "native_visible")
    canonical = [{key: row[key] for key in fields} for row in ordered]
    digest = hashlib.sha256(json.dumps(canonical, ensure_ascii=True, separators=(",", ":"),
                                      sort_keys=True).encode("utf-8")).hexdigest()
    return digest, [row["run_id"] for row in ordered]


def _session_seal_metadata(db, rows: list[dict], thread_id: str, source: str, route: str) -> tuple[dict | None, str]:
    window = session_window(db, thread_id, source, route)
    if not isinstance(window, dict):
        return None, "session_window_unavailable"
    opened = _parse_utc(window.get("opened_at"))
    expires = _parse_utc(window.get("expires_at"))
    if opened is None or expires is None or expires <= opened:
        return None, "session_window_invalid"
    digest, run_ids = _snapshot(rows)
    return ({"thread_id": thread_id, "source": source, "route": route,
             "cohort_hash": digest, "run_count": len(run_ids),
             "opened_at": window["opened_at"], "expires_at": window["expires_at"]}, "ok")


def _read_cohort(db, thread_id: str) -> list[dict] | None:
    rows = db.execute("SELECT * FROM visible_agent_runs WHERE thread_id=? ORDER BY run_id LIMIT ?",
                      (thread_id, MAX_COHORT_RUNS + 1)).fetchall()
    if not rows or len(rows) > MAX_COHORT_RUNS:
        return None
    return [dict(row) for row in rows]


def _check_native_binding(runtime, rows: list[dict], execution_binding: dict | None) -> tuple[dict | None, str]:
    binding = None
    for row in rows:
        current = episode_archive._binding(runtime, execution_binding, row["created_at"],
                                           allow_config_rotation=False)
        if current is None:
            return None, "execution_binding_invalid"
        if binding is not None and current != binding:
            return None, "execution_binding_conflict"
        binding = current
    return binding, "ok"


def _check_terminal_cohort(runtime, db, rows: list[dict], thread_id: str,
                           source: str) -> tuple[bool, str]:
    if not rows:
        return False, "session_cohort_empty"
    expected_source = _source_for_runtime(runtime)
    if source != expected_source:
        return False, "session_source_mismatch"
    for row in rows:
        if (row["source"] != source or row["route"] != runtime.bound_route
                or row["scope_version"] != SESSION_SCOPE or row["thread_id"] != thread_id
                or row["native_requested"] != 1 or row["native_visible"] != 1):
            return False, "session_cohort_binding_invalid"
        if row["status"] in {"queued", "running", "unknown"}:
            return False, "session_run_unresolved"
        if row["delivery_status"] == "send_unknown":
            return False, "delivery_unresolved"
        actions = db.execute(
            "SELECT action_id,kind,status,receipt_id,turn_closed FROM visible_agent_actions "
            "WHERE route=? AND task_ref=? AND run_id=? ORDER BY action_id",
            (runtime.bound_route, row["task_ref"], row["run_id"])).fetchall()
        if any(action["status"] in {"attempting", "unknown", "queued"} for action in actions):
            return False, "delivery_unresolved"
        if any(action["status"] not in {"accepted", "refused", "silent", "failed", "cancelled"}
               for action in actions):
            return False, "action_unresolved"
        terminal, _source_hash, evidence = episode_archive._source_job_terminal(
            runtime, row, row["run_id"], actions, db)
        stage_terminal = row["delivery_status"] in {"send_accepted", "send_rejected", "silent"}
        failure_terminal = evidence == "worker_job_exhausted"
        aggregate_receipt = evidence in {"task_result_terminal_receipt", "accepted_event_terminal_receipt",
                                         "mood_wake_terminal_receipt", "private_source_terminal_receipt",
                                         "private_compacted_transport_receipt", "legacy_source_terminal_receipt"}
        terminal = terminal and ((stage_terminal and episode_archive._result_stage_actions(row, actions))
                                 or failure_terminal or aggregate_receipt)
        if not terminal:
            return False, evidence or "source_not_sealed"
        if not _source_process_gone(row["cli_pid"], row["updated_at"]):
            return False, "source_process_active_or_unknown"
    if not _native_turn_finished(thread_id):
        return False, "native_end_unproven"
    return True, "ok"


def _append_event(db, run_id: str, event_type: str, metadata: dict) -> None:
    safe = json.dumps(metadata, separators=(",", ":"), ensure_ascii=True, sort_keys=True)
    prior = db.execute("SELECT event_type,metadata_json FROM visible_agent_events WHERE run_id=? ORDER BY seq DESC LIMIT 1",
                       (run_id,)).fetchone()
    if prior and prior["event_type"] == event_type and prior["metadata_json"] == safe:
        return
    seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM visible_agent_events WHERE run_id=?", (run_id,)).fetchone()[0]
    db.execute("INSERT INTO visible_agent_events VALUES(?,?,?,?,?)",
               (run_id, seq, event_type, datetime.now(timezone.utc).isoformat(), safe))


def _pending(db, run_id: str, code: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    prior = db.execute("SELECT seq,at,metadata_json FROM visible_agent_events WHERE run_id=? "
                       "AND event_type='session.archive.pending' ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()
    if prior:
        try:
            metadata = json.loads(prior["metadata_json"])
        except (TypeError, ValueError):
            metadata = None
        if isinstance(metadata, dict) and metadata.get("status") == "pending" and metadata.get("code") == code:
            attempts = metadata.get("attempt_count", 1)
            if type(attempts) is not int or attempts < 1:
                attempts = 1
            first = metadata.get("first_attempt_at")
            if not isinstance(first, str):
                first = prior["at"]
            metadata = {"status": "pending", "code": code, "first_attempt_at": first,
                        "attempt_count": attempts + 1, "last_attempt_at": now}
            db.execute("UPDATE visible_agent_events SET at=?,metadata_json=? WHERE run_id=? AND seq=?",
                       (now, json.dumps(metadata, separators=(",", ":"), sort_keys=True), run_id, prior["seq"]))
            return
    _append_event(db, run_id, "session.archive.pending",
                  {"status": "pending", "code": code, "first_attempt_at": now,
                   "attempt_count": 1, "last_attempt_at": now})


def _record_pending(runtime, run_id: str, code: str) -> None:
    with closing(runtime._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        _pending(db, run_id, code)
        db.commit()


def _record_completed(runtime, run_ids: list[str], metadata: dict) -> None:
    with closing(runtime._connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        for run_id in run_ids:
            _append_event(db, run_id, "session.archive.completed",
                          {"status": "archived", "thread_id": metadata["thread_id"],
                           "source": metadata["source"], "route": metadata["route"],
                           "cohort_hash": metadata["cohort_hash"]})
        db.commit()


def _sealed_metadata(db, rows: list[dict], expected: dict) -> bool:
    for row in rows:
        seals = db.execute("SELECT metadata_json FROM visible_agent_events WHERE run_id=? "
                           "AND event_type='session.sealed' ORDER BY seq", (row["run_id"],)).fetchall()
        if len(seals) != 1:
            return False
        try:
            value = json.loads(seals[0]["metadata_json"])
        except (TypeError, ValueError):
            return False
        if value != expected:
            return False
    return True


def archive_source_session(runtime, run_id: str, execution_binding: dict | None = None,
                           *, now: datetime | None = None) -> dict[str, str]:
    """Archive one expired, fully terminal, exact-source native session cohort.

    A young session returns ``retained`` without any native archive operation.
    The SQLite seal is committed before transport RPC; native readback, not the
    RPC response alone, is the authority for reporting ``archived``.
    """
    if runtime.read_only:
        return {"status": "refused", "code": "read_only_runtime"}
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", run_id):
        return {"status": "refused", "code": "run_id_invalid"}
    source = _source_for_runtime(runtime)
    code = "session_not_sealed"
    try:
        current = _now_utc(now)
        with closing(runtime._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            anchor = db.execute("SELECT * FROM visible_agent_runs WHERE run_id=? AND route=?",
                                (run_id, runtime.bound_route)).fetchone()
            if (not anchor or anchor["source"] != source or anchor["scope_version"] != SESSION_SCOPE
                    or anchor["native_requested"] != 1 or anchor["native_visible"] != 1
                    or not THREAD_ID.fullmatch(anchor["thread_id"] or "")
                    or anchor["thread_id"] in PROTECTED_THREADS):
                db.rollback()
                return {"status": "refused", "code": "session_binding_invalid"}
            thread_id = anchor["thread_id"]
            rows = _read_cohort(db, thread_id)
            if rows is None:
                db.rollback()
                return {"status": "archive_pending", "code": "session_cohort_unavailable"}
            # A native page is never archived when any ledger run points to it
            # under another source, route, or lifecycle namespace.
            if any(row["source"] != source or row["route"] != runtime.bound_route
                   or row["scope_version"] != SESSION_SCOPE or row["native_requested"] != 1
                   or row["native_visible"] != 1 for row in rows):
                db.rollback()
                return {"status": "archive_pending", "code": "session_cohort_binding_invalid"}
            metadata, window_code = _session_seal_metadata(db, rows, thread_id, source, runtime.bound_route)
            if metadata is None:
                db.rollback()
                return {"status": "archive_pending", "code": window_code}
            expires = _parse_utc(metadata["expires_at"])
            if expires is None:
                db.rollback()
                return {"status": "archive_pending", "code": "session_window_invalid"}
            if current < expires:
                db.rollback()
                return {"status": "retained", "code": "session_window_active"}

            already_sealed = session_is_sealed(db, thread_id, source, runtime.bound_route)
            if already_sealed and not _sealed_metadata(db, rows, metadata):
                _pending(db, rows[0]["run_id"], "session_seal_conflict")
                db.commit()
                return {"status": "archive_pending", "code": "session_seal_conflict"}
            terminal, terminal_code = _check_terminal_cohort(runtime, db, rows, thread_id, source)
            if not terminal:
                _pending(db, rows[0]["run_id"], terminal_code)
                db.commit()
                return {"status": "archive_pending", "code": terminal_code}
            binding, binding_code = _check_native_binding(runtime, rows, execution_binding)
            if binding is None:
                _pending(db, rows[0]["run_id"], binding_code)
                db.commit()
                return {"status": "archive_pending", "code": binding_code}

            if not already_sealed:
                for row in rows:
                    _append_event(db, row["run_id"], "session.sealed", metadata)
            elif not _sealed_metadata(db, rows, metadata):
                _pending(db, rows[0]["run_id"], "session_seal_conflict")
                db.commit()
                return {"status": "archive_pending", "code": "session_seal_conflict"}
            db.commit()

        # The transaction is closed before any native desktop RPC/readback.
        native_archived = runtime._native_thread_archived(thread_id)
        if native_archived is not True:
            try:
                episode_archive._native_archive(runtime, thread_id, binding)
            except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
                pass
            native_archived = runtime._native_thread_archived(thread_id)
        if native_archived is not True:
            _record_pending(runtime, rows[0]["run_id"], "native_archive_unconfirmed")
            return {"status": "archive_pending", "code": "native_archive_unconfirmed"}
        _record_completed(runtime, [row["run_id"] for row in rows], metadata)
        return {"status": "archived"}
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError):
        try:
            _record_pending(runtime, run_id, code)
        except Exception:
            pass
        return {"status": "archive_pending", "code": "ledger_unavailable"}
