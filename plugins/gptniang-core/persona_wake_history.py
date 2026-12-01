"""Read-only, owner-bound projection of daily mood rules and natural wake dice."""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any

try:
    from .bridge import OWNER_SESSION, PROFILE_ROOT, PROJECT_ROOT
    from .persona_status import _personal_runtime_field, _read_status_record
except ImportError:  # pragma: no cover - local-script import style used by tests
    from bridge import OWNER_SESSION, PROFILE_ROOT, PROJECT_ROOT
    from persona_status import _personal_runtime_field, _read_status_record


_TIMEZONE = "Asia/Shanghai"
_UTC8 = timezone(timedelta(hours=8))
_DICE_LIMIT = 200  # The native scheduler allows at most one roll per ten-minute slot.
_WAKE_OUTCOMES = {"critical_low", "critical_high", "ordinary_wake"}
_OUTCOMES = _WAKE_OUTCOMES | {"ordinary_pass"}
_INTERNAL_STATUSES = {"no_work", "paused", "completed", "failed", "superseded"}
_INTERNAL_REASONS = {None, "no_ready_verified_item", "wake_learning_unavailable",
                     "source_or_control_changed", "cross_scope_result_unavailable"}
_ACTION_KINDS = {None, "public_read", "link_discovery", "trial_reconcile", "question_clue_review", "question_revisit"}
_CHOICES = {"reply", "silent", "task", "continue_learning", "stop_learning"}
_WILLINGNESS = {"willing", "reluctant", "unwilling", "undecided"}
_ACTION_KINDS_VISIBLE = {"reply", "close", "start_task"}
_ACTION_STATUSES = {"accepted", "unknown", "refused", "silent", "attempting", "queued"}


def _day_today() -> str:
    # Windows installations may not ship the IANA tzdata package. The product
    # timezone is fixed UTC+8; this fallback preserves the exact Shanghai date.
    return datetime.now(_UTC8).date().isoformat()


def _valid_day(value: Any) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _safe_db(path: Path) -> sqlite3.Connection:
    if path.is_symlink() or not path.is_file() or path.resolve(strict=True) != path:
        raise OSError("database_unavailable")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA busy_timeout=250")
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row["name"]) for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _source(db: str, record: str) -> dict[str, str]:
    return {"database": db, "record": record}


def _project_rules(row: sqlite3.Row | None, configured: bool | None) -> dict[str, Any]:
    src = _source("companion-events.sqlite", "companion_daily_mood")
    if row is None:
        return {"state": "not_initialized", "configured_enabled": configured,
                "points": None, "probability": None, "source": src}
    try:
        raw = json.loads(row["rules_json"])
        points = raw.get("points") if isinstance(raw, dict) else None
        if row["rules_status"] not in {"complete", "fallback"}:
            return {"state": "pending", "configured_enabled": configured, "points": None,
                    "probability": None, "version": int(row["rules_version"]),
                    "status": str(row["rules_status"]), "fallback": bool(row["rules_fallback"]),
                    "initial_mood": row["initial_mood"], "updated_at": row["updated_at"], "source": src}
        if (not isinstance(points, list) or len(points) > 18
                or int(row["rules_version"]) >= 2 and not 1 <= len(points) <= 5
                or any(type(point) is not int or point < 2 or point > 19 for point in points)
                or len(set(points)) != len(points)):
            raise ValueError("rules_invalid")
        points = sorted(points)
        wake_points = sorted(set(points) | {1, 20})
        fallback = bool(row["rules_fallback"])
        reason_raw = row["rules_reason"]
        reason = None
        if isinstance(reason_raw, str) and not fallback and len(reason_raw) <= 240:
            candidate = "".join(ch for ch in reason_raw if ch >= " " and ch != "\x7f")
            if (candidate and not re.search(r"(?i)(https?://|api[_-]?key|access[_-]?token|password|secret|authorization)", candidate)):
                reason = candidate
        return {"state": "recorded", "configured_enabled": configured, "points": points,
                "probability": {"wake_points": wake_points, "numerator": len(wake_points),
                                "denominator": 20, "source": "原生1..20均匀骰点；规则点命中，1和20固定触发"},
                "version": int(row["rules_version"]), "status": str(row["rules_status"]),
                "fallback": fallback,
                "reason_status": "fallback" if fallback else "recorded" if reason else "redacted_or_not_recorded",
                "reason": reason, "card_id": row["card_id"], "initial_mood": row["initial_mood"],
                "current_mood": row["current_mood"], "mood_version": int(row["version"]),
                "fixed_trigger_points": [1, 20], "point_range": [1, 20],
                "mood_effects": {"1": -1, "20": 1.5, "other": 0},
                "updated_at": row["updated_at"], "source": src}
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return {"state": "unavailable", "configured_enabled": configured,
                "points": None, "probability": None, "source": src}


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _rule_versions(row: sqlite3.Row | None) -> dict[str, Any]:
    if row is None:
        return {"history": [], "upgrade": None}
    history = []
    try:
        entries = json.loads(row["rules_history_json"])
        if not isinstance(entries, list):
            raise ValueError("rule_history_invalid")
        for entry in entries:
            if not isinstance(entry, dict) or type(entry.get("version")) is not int:
                raise ValueError("rule_history_invalid")
            points = entry.get("points")
            if (not isinstance(points, list) or len(points) > 18
                    or any(type(p) is not int or p < 2 or p > 19 for p in points)
                    or len(set(points)) != len(points)):
                raise ValueError("rule_history_invalid")
            history.append({"version": entry["version"], "points": points,
                "fallback": entry.get("fallback") is True,
                "status": entry.get("status") if entry.get("status") in {"complete", "fallback"} else "unknown",
                "effective_from": entry.get("effective_from"),
                "effective_until": entry.get("effective_until"),
                "timestamp_quality": entry.get("timestamp_quality")})
        pending = json.loads(row["rules_upgrade_json"]) if row["rules_upgrade_json"] else None
        upgrade = ({"version": pending["version"], "status": pending["status"]}
                   if isinstance(pending, dict) and pending.get("version") == 2
                   and pending.get("status") in {"pending", "started"} else None)
        return {"history": history, "upgrade": upgrade}
    except (ValueError, TypeError, KeyError):
        return {"history": [], "upgrade": None, "history_status": "unavailable"}


def _internal_result(conn: sqlite3.Connection, event_id: str) -> dict[str, Any]:
    src = _source("companion-events.sqlite", "companion_wake_internal_results")
    if not _has_table(conn, "companion_wake_internal_results"):
        return {"state": "unrecorded", "source": src}
    try:
        cols = _columns(conn, "companion_wake_internal_results")
        required = {"event_id", "status", "reason", "action_kind", "finished_at"}
        if not required <= cols:
            return {"state": "unavailable", "source": src}
        row = conn.execute("""SELECT status,reason,action_kind,finished_at
            FROM companion_wake_internal_results WHERE event_id=? LIMIT 1""", (event_id,)).fetchone()
        if row is None:
            return {"state": "unrecorded", "source": src}
        status, reason, action_kind, finished_at = (row["status"], row["reason"], row["action_kind"], row["finished_at"])
        if status not in _INTERNAL_STATUSES or reason not in _INTERNAL_REASONS or action_kind not in _ACTION_KINDS:
            return {"state": "unavailable", "source": src}
        labels = {"no_work": "当次没有可继续的内部事项", "paused": "内部事项因暂停而未继续",
                  "completed": "内部事项已完成", "failed": "内部事项执行失败", "superseded": "内部事项已被更新事项取代"}
        return {"state": "recorded", "status": status, "label": labels[status],
                "reason": reason, "action_kind": action_kind, "finished_at": finished_at, "source": src}
    except sqlite3.Error:
        return {"state": "unavailable", "source": src}


def _safe_public_source(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, str) or len(value) > 180:
        return None
    try:
        from urllib.parse import urlsplit
        parsed = urlsplit(value)
        if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
            return None
        host = parsed.hostname.lower()[:120]
        # Strip query and fragment because either can contain a private topic.
        path = parsed.path[:180] or "/"
        return {"host": host, "path": path, "label": host + path}
    except ValueError:
        return None


def _safe_agenda_result(agenda: Any, result_json: Any, result_hash: Any) -> dict[str, Any] | None:
    decoded = agenda._decode_result(result_json, result_hash)
    if decoded is None:
        return None
    try:
        clean = agenda._safe_result(decoded)
    except Exception:
        return None
    return clean if clean == decoded else None


_SELF_ACTIVITY_KINDS = {"continue_question", "curiosity", "explore", "draw", "rest", "wait"}
_DEFERRED_STATUSES = {"pending", "claimed", "ready", "delivering", "delivered", "unknown", "failed", "cancelled"}
_DEFERRED_RESULT_STATUSES = {"ready", "delivering", "delivered", "unknown", "failed", "cancelled"}


def _verified_json(raw: Any, expected_hash: Any) -> Any | None:
    if (not isinstance(raw, str) or len(raw) > 2_000_000
            or not isinstance(expected_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_hash)):
        return None
    try:
        value = json.loads(raw)
        digest = hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()
        return value if digest == expected_hash else None
    except (ValueError, TypeError, RecursionError):
        return None


def _safe_activity_text(value: Any, limit: int = 400) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        return None
    return value.strip()


def _brain_row_valid(row: sqlite3.Row, scope: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    try:
        decision = json.loads(row["decision_json"])
        outcome = json.loads(row["outcome_json"])
        if (not isinstance(decision, dict) or not isinstance(outcome, dict)
                or not re.fullmatch(r"act_[0-9a-f]{64}", str(row["action_id"]))):
            return None
        digest = hashlib.sha256(_canonical([scope, _canonical(decision), row["action"],
                                            _canonical(outcome)]).encode("utf-8")).hexdigest()
        if digest != row["payload_sha256"]:
            return None
        activity = decision.get("self_activity")
        if (not isinstance(activity, dict) or set(activity) != {"kind", "focus", "reason"}
                or activity.get("kind") not in _SELF_ACTIVITY_KINDS
                or not _safe_activity_text(activity.get("focus"), 160)
                or not _safe_activity_text(activity.get("reason"), 160)):
            return None
        return decision, outcome
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


def _verified_deferred_result(raw: Any, digest: Any) -> tuple[dict[str, Any], dict[str, Any]] | None:
    result = _verified_json(raw, digest)
    if not isinstance(result, dict):
        return None
    # A canonical digest proves stored-byte integrity only. Semantic success is
    # exposed separately and only when the result itself states it.
    summary = _safe_activity_text(result.get("summary"), 400)
    inner: dict[str, Any] = {}
    is_json_text = False
    text_value = result.get("text")
    if isinstance(text_value, str) and len(text_value) <= 200_000:
        try:
            parsed = json.loads(text_value)
            if isinstance(parsed, dict):
                inner = parsed
                is_json_text = True
        except (ValueError, TypeError, RecursionError):
            pass
        if summary is None and not is_json_text:
            summary = _safe_activity_text(text_value, 400)
    status = inner.get("status", result.get("status"))
    if isinstance(status, str) and not re.fullmatch(r"[a-z_]{1,40}", status):
        status = None
    reason = _safe_activity_text(inner.get("reason", result.get("reason")), 120)
    if summary is None:
        summary = next((_safe_activity_text(inner.get(key), 400) for key in
                        ("summary", "understanding", "finding", "feeling", "source_fact_excerpt")
                        if _safe_activity_text(inner.get(key), 400)), None)
    source_value = inner.get("source", result.get("source", result.get("url")))
    source = _safe_public_source(source_value)
    finding = _safe_activity_text(inner.get("finding", result.get("finding")), 400)
    understanding = _safe_activity_text(inner.get("understanding", result.get("understanding")), 400)
    unknown = _safe_activity_text(inner.get("remaining_unknown", result.get("remaining_unknown")), 400)
    excerpt = _safe_activity_text(inner.get("source_fact_excerpt", result.get("source_fact_excerpt")), 400)
    feeling = _safe_activity_text(inner.get("feeling", result.get("feeling")), 400)
    semantic_verified = inner.get("result_verified", result.get("result_verified"))
    if type(semantic_verified) is not bool:
        semantic_verified = None
    projection: dict[str, Any] = {"integrity_verified": True}
    if semantic_verified is not None:
        projection["result_verified"] = semantic_verified
    if status is not None:
        projection["status"] = status
    if reason:
        projection["reason"] = reason
    if summary:
        projection["summary"] = summary
    if source:
        projection["source"] = source
    if excerpt:
        projection["source_fact_excerpt"] = excerpt
    if feeling:
        projection["feeling"] = feeling
    if finding:
        projection["finding"] = finding
    if understanding:
        projection["understanding"] = understanding
    if unknown:
        projection["remaining_unknown"] = unknown
    kind = result.get("kind")
    if kind == "outcome":
        projection["kind"] = "outcome"
        outcome = result.get("outcome")
        code = result.get("code")
        if isinstance(outcome, str) and re.fullmatch(r"[a-z_]{1,40}", outcome):
            projection["outcome"] = outcome
        if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,80}", code):
            projection["code"] = code
            projection.setdefault("reason", code)
    elif kind == "file":
        projection["kind"] = "file"
        projection.setdefault("summary", "返回文件记录")
    elif kind == "text":
        projection["kind"] = "text"
    return result, projection


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _within_utc(value: Any, start: Any, end: Any) -> bool:
    instant, lower, upper = _parse_utc(value), _parse_utc(start), _parse_utc(end)
    return instant is not None and lower is not None and upper is not None and lower <= instant <= upper


def _project_self_activity(profile: Path, route: dict[str, Any], event: sqlite3.Row | None,
                           dice_id: str, fifo_state: str) -> dict[str, Any] | None:
    """Project a verified owner decision and its exact Deferred task/result, if any."""
    if event is None or fifo_state != "read" or event["state"] != "settled":
        return None
    run_id = event["run_id"]
    started, ended = event["created_at"], event["settled_at"]
    task_ref = "task." + dice_id
    if (not isinstance(run_id, str) or not run_id or not isinstance(started, str)
            or not isinstance(ended, str) or ended < started):
        return None
    ledger_path = profile / "qq-worker-state" / "accepted-ledger.sqlite"
    brain_scope = {"channel": "private", "session_id": OWNER_SESSION,
                   "conversation_id": str(route["master_qq"])}
    try:
        with closing(_safe_db(ledger_path)) as conn:
            if not {"visible_agent_runs", "nai_brain_outcomes"} <= {
                str(row["name"]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }:
                return None
            run = conn.execute("""SELECT run_id,task_ref,source,route,status,created_at,updated_at
                FROM visible_agent_runs WHERE run_id=? AND task_ref=? AND source='qq_private' AND route='owner' LIMIT 1""",
                (run_id, task_ref)).fetchone()
            if (run is None or run["status"] in {"queued", "running"}
                    or not _within_utc(run["created_at"], started, ended)
                    or not _within_utc(run["updated_at"], run["created_at"], ended)):
                return None
            rows = conn.execute("""SELECT action_id,decision_json,action,outcome_json,recorded_at,payload_sha256
                FROM nai_brain_outcomes WHERE channel='private' AND session_id=? AND conversation_id=?
                  AND recorded_at>=? AND recorded_at<=? ORDER BY recorded_at LIMIT 16""",
                (OWNER_SESSION, str(route["master_qq"]), started, ended)).fetchall()
            valid: list[tuple[sqlite3.Row, dict[str, Any], dict[str, Any]]] = []
            for row in rows:
                parsed = _brain_row_valid(row, brain_scope)
                if parsed is None:
                    continue
                decision, outcome = parsed
                if (outcome.get("runId") == run_id and outcome.get("sourceTaskRef") == task_ref
                        and _within_utc(row["recorded_at"], run["created_at"], run["updated_at"])):
                    valid.append((row, decision, outcome))
            if not valid:
                return None
            # Multiple verified decisions in one turn are possible; the latest
            # exact decision is the final recorded self-activity for that turn.
            row, decision, outcome = valid[-1]
            activity = dict(decision["self_activity"])
            details: dict[str, Any] = {"kind": activity["kind"],
                                       "focus": activity["focus"],
                                       "reason": activity["reason"]}
            decision_outcome: dict[str, Any] = {}
            outcome_status = outcome.get("status")
            if isinstance(outcome_status, str) and re.fullmatch(r"[a-z_]{1,40}", outcome_status):
                decision_outcome["status"] = outcome_status
            outcome_reason = _safe_activity_text(outcome.get("reason"), 120)
            if outcome_reason:
                decision_outcome["reason"] = outcome_reason
            outcome_code = outcome.get("code")
            if isinstance(outcome_code, str) and re.fullmatch(r"[a-z_]{1,80}", outcome_code):
                decision_outcome["code"] = outcome_code
            if decision_outcome:
                details["decision_outcome"] = decision_outcome
            task_id = outcome.get("task_id", outcome.get("taskId"))
            if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", task_id):
                return details
            if row["action"] != "task":
                return details
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return None

    deferred_path = profile / "qq-worker-state" / "deferred-tasks.sqlite"
    try:
        with closing(_safe_db(deferred_path)) as conn:
            if not _has_table(conn, "deferred_tasks"):
                return details
            cols = _columns(conn, "deferred_tasks")
            required = {"task_id", "session_id", "bot_id", "conversation_kind", "conversation_id",
                        "input_hash", "input_json", "status", "run_id", "result_id", "result_hash",
                        "result_json", "receipt_state", "consumption_state", "created_at", "updated_at"}
            if not required <= cols:
                return details
            task = conn.execute("""SELECT task_id,session_id,bot_id,conversation_kind,conversation_id,
                input_hash,input_json,status,run_id,result_id,result_hash,result_json,receipt_state,
                consumption_state,created_at,updated_at FROM deferred_tasks WHERE task_id=? LIMIT 1""",
                (task_id,)).fetchone()
            if task is None:
                return details
            raw_input = task["input_json"]
            try:
                input_value = json.loads(raw_input) if isinstance(raw_input, str) and len(raw_input) <= 500_000 else None
            except (ValueError, TypeError, RecursionError):
                input_value = None
            input_hash = hashlib.sha256(_canonical(input_value).encode("utf-8")).hexdigest() if isinstance(input_value, dict) else None
            if (task["session_id"] != OWNER_SESSION or task["bot_id"] != str(route["bot_qq"])
                    or task["conversation_kind"] != "private" or task["conversation_id"] != str(route["master_qq"])
                    or task["input_hash"] != input_hash or not isinstance(input_value, dict)
                    or input_value.get("sourceTaskRef") != str(event["event_id"])
                    or not _within_utc(task["created_at"], started, ended)
                    or task["task_id"] != task_id or not isinstance(task["status"], str)
                    or task["status"] not in _DEFERRED_STATUSES):
                return details
            details["task"] = {"status": task["status"],
                               "consumption_state": task["consumption_state"]
                               if isinstance(task["consumption_state"], str) else None}
            if isinstance(task["receipt_state"], str) and re.fullmatch(r"[A-Z_]{1,40}", task["receipt_state"]):
                details["task"]["receipt_state"] = task["receipt_state"]
            result_pair = (_verified_deferred_result(task["result_json"], task["result_hash"])
                           if task["status"] in _DEFERRED_RESULT_STATUSES
                           else None)
            if result_pair is not None:
                _raw_result, projected_result = result_pair
                details["result"] = projected_result
            details["details"] = {key: task[key] for key in
                ("task_id", "input_hash", "result_id", "result_hash", "run_id", "created_at", "updated_at")
                if isinstance(task[key], str)}
            details["details"]["source_task_ref"] = input_value["sourceTaskRef"]
            next_activity = _next_activity_for_task(ledger_path, route, task, task_id, result_pair is not None)
            if next_activity is not None:
                details["next_activity"] = next_activity
            return details
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return details


def _next_activity_for_task(ledger_path: Path, route: dict[str, Any], task: sqlite3.Row,
                            task_id: str, result_verified: bool) -> dict[str, Any] | None:
    if (not result_verified or task["status"] not in _DEFERRED_RESULT_STATUSES
            or task["consumption_state"] != "consumed"):
        return None
    task_ref = "task." + task_id
    scope = {"channel": "private", "session_id": OWNER_SESSION,
             "conversation_id": str(route["master_qq"])}
    try:
        with closing(_safe_db(ledger_path)) as conn:
            rows = conn.execute("""SELECT o.action_id,o.decision_json,o.action,o.outcome_json,o.recorded_at,o.payload_sha256
                FROM nai_brain_outcomes o WHERE o.channel='private' AND o.session_id=? AND o.conversation_id=?
                  AND json_valid(o.decision_json)
                  AND CASE WHEN json_valid(o.outcome_json) THEN json_extract(o.outcome_json,'$.sourceTaskRef') END=?
                ORDER BY o.recorded_at DESC LIMIT 16""",
                (OWNER_SESSION, str(route["master_qq"]), task_ref)).fetchall()
            for row in rows:
                parsed = _brain_row_valid(row, scope)
                if parsed is None:
                    continue
                decision, outcome = parsed
                run_id = outcome.get("runId")
                if (outcome.get("sourceTaskRef") != task_ref or not isinstance(run_id, str)
                        or not _within_utc(row["recorded_at"], task["created_at"], task["updated_at"])):
                    continue
                run = conn.execute("""SELECT status,created_at,updated_at FROM visible_agent_runs
                    WHERE run_id=? AND task_ref=? AND source='qq_private' AND route='owner' LIMIT 1""",
                    (run_id, task_ref)).fetchone()
                if (run is None or run["status"] not in {"completed", "silent"}
                        or not _within_utc(run["created_at"], task["created_at"], row["recorded_at"])
                        or not _within_utc(row["recorded_at"], run["created_at"], run["updated_at"])
                        or (_parse_utc(task["updated_at"]) is None
                            or _parse_utc(task["updated_at"]) < _parse_utc(row["recorded_at"]))):
                    continue
                activity = decision.get("self_activity")
                if not isinstance(activity, dict) or activity.get("kind") not in _SELF_ACTIVITY_KINDS:
                    continue
                return {"kind": activity["kind"], "focus": activity["focus"], "reason": activity["reason"]}
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return None
    return None


def _safe_reason(value: Any) -> str | None:
    allowed = {"model_execution_failed", "source_changed", "link_discovery", "no_relevant_link",
               "clue_reviewed", "source_unreadable", "source_changed_before_finish", "stale",
               "result_unverified", "cross_scope_result_unavailable", "no_ready_verified_item"}
    return value if isinstance(value, str) and value in allowed else None


def _agenda_evidence(project: Path, profile: Path, route: dict[str, Any], event_ids: list[str]) -> dict[str, dict[str, Any]]:
    src = _source("canonical-learning-catalog", "companion_learning_agenda.last_trigger_id + attempt_history_json")
    result = {event_id: {"state": "unrecorded", "count": 0, "items": [], "history_state": "verified", "source": src}
              for event_id in event_ids}
    if not event_ids:
        return result
    try:
        runtime = str(project / "tools" / "companion-runtime")
        if runtime not in sys.path:
            sys.path.append(runtime)
        import companion_learning_agenda as agenda
        scope = {"personaId": "wakaba_mutsumi", "sessionId": OWNER_SESSION, "kind": "private",
                 "conversationId": str(route["master_qq"]), "botId": str(route["bot_qq"])}
        conn, key, *_ = agenda._open(profile, scope, write=False)
        conn.row_factory = sqlite3.Row
        with closing(conn):
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='companion_learning_agenda'").fetchone():
                return result
            cols = _columns(conn, "companion_learning_agenda")
            current_trigger_expr = "last_trigger_id" if "last_trigger_id" in cols else "NULL"
            history_expr = "attempt_history_json" if "attempt_history_json" in cols else "NULL"
            result_hash_expr = "result_hash" if "result_hash" in cols else "NULL"
            action_kind_expr = "action_kind" if "action_kind" in cols else "NULL"
            question_id_expr = "question_id" if "question_id" in cols else "NULL"
            question_revision_expr = "question_revision" if "question_revision" in cols else "NULL"
            marks = ",".join("?" for _ in event_ids)
            try:
                conn.execute("SELECT json_valid('[]') AS available").fetchone()
                json_available = True
            except sqlite3.Error:
                json_available = False
            if "attempt_history_json" not in cols:
                for event_id in event_ids:
                    result[event_id]["history_state"] = "not_recorded_legacy"
            elif not json_available:
                for event_id in event_ids:
                    result[event_id]["history_state"] = "unavailable"
            history_predicate = "0"
            if "attempt_history_json" in cols and json_available:
                history_predicate = f"(CASE WHEN json_valid(attempt_history_json) THEN EXISTS (SELECT 1 FROM json_each(attempt_history_json) AS history WHERE json_extract(history.value,'$.trigger_id') IN ({marks})) ELSE 0 END)"
                malformed = conn.execute("""SELECT 1 FROM companion_learning_agenda WHERE scope_key=?
                    AND attempt_history_json IS NOT NULL AND NOT json_valid(attempt_history_json) LIMIT 1""", (key,)).fetchone()
                if malformed:
                    for event_id in event_ids:
                        result[event_id]["history_state"] = "unverified"
            current_predicate = f"last_trigger_id IN ({marks})" if "last_trigger_id" in cols else "0"
            where = f"scope_key=? AND (({current_predicate}) OR {history_predicate})"
            params: list[Any] = [key, *event_ids]
            if history_predicate != "0":
                params.extend(event_ids)
            rows = conn.execute(f"""SELECT agenda_id,source_kind,source_id,source_hash,source_revision,
                candidate_id,revision,url,status,attempt_count,lease_until,updated_at,result_json,
                {action_kind_expr} AS action_kind,{current_trigger_expr} AS last_trigger_id,
                {question_id_expr} AS question_id,{question_revision_expr} AS question_revision,
                {history_expr} AS attempt_history_json,{result_hash_expr} AS result_hash
                FROM companion_learning_agenda WHERE {where} ORDER BY updated_at DESC,agenda_id LIMIT 200""", params).fetchall()
        wanted = set(event_ids)
        for row in rows:
            item_context = {"agenda_id": row["agenda_id"], "source_kind": row["source_kind"],
                            "source_id": row["source_id"], "source_hash": row["source_hash"],
                            "source_revision": row["source_revision"], "candidate_id": row["candidate_id"],
                            "revision": row["revision"], "url": row["url"],
                            "action_kind": row["action_kind"], "question_id": row["question_id"],
                            "question_revision": row["question_revision"]}
            current_trigger = row["last_trigger_id"]
            if current_trigger in wanted:
                clean = _safe_agenda_result(agenda, row["result_json"], row["result_hash"])
                item = {"agenda_id": row["agenda_id"], "trigger_id": current_trigger,
                        "attempt_no": row["attempt_count"],
                        "status": row["status"], "action_kind": row["action_kind"],
                        "finished_at": row["updated_at"], "source": _safe_public_source(row["url"]),
                        "source_sha256": clean.get("source_sha256") if clean else None,
                        "result_hash": row["result_hash"] if isinstance(row["result_hash"], str) and re.fullmatch(r"[a-f0-9]{64}", row["result_hash"]) else None,
                        "reason": _safe_reason(clean.get("reason")) if clean else None,
                        "reason_recorded": bool(clean and clean.get("reason")), "result_verified": clean is not None,
                        "source_kind": row["source_kind"]}
                result[current_trigger]["items"].append(item)
            raw_history = row["attempt_history_json"]
            if raw_history is not None:
                try:
                    history = agenda._decode_attempt_history(raw_history, item_context)
                except Exception:
                    history = None
                if history is None:
                    for event_id in wanted:
                        result[event_id]["history_state"] = "unverified"
                    continue
                for attempt in history:
                    trigger_id = attempt.get("trigger_id")
                    if trigger_id not in wanted:
                        continue
                    item = {"agenda_id": row["agenda_id"], "trigger_id": trigger_id,
                            "attempt_no": attempt["attempt_no"],
                            "status": attempt["status"], "action_kind": attempt["action_kind"],
                            "finished_at": attempt["completed_at"], "source": _safe_public_source(attempt.get("source")),
                            "source_sha256": attempt.get("source_sha256"), "result_hash": attempt["result_hash"],
                            "reason": _safe_reason(attempt.get("reason")),
                            "reason_recorded": bool(attempt.get("reason")), "result_verified": True,
                            "source_kind": row["source_kind"]}
                    result[trigger_id]["items"].append(item)
        for event_id in event_ids:
            entries = result[event_id]["items"]
            unique = {}
            for item in entries:
                key = (item.get("agenda_id"), item.get("attempt_no"), item.get("trigger_id"), item.get("result_hash"))
                unique[key] = item
            entries = list(unique.values())
            entries.sort(key=lambda item: (item.get("attempt_no") or 0, item.get("finished_at") or ""))
            result[event_id]["items"] = entries
            result[event_id]["count"] = len(entries)
            result[event_id]["state"] = ("recorded" if any(item.get("result_verified") for item in entries)
                                          else "unverified" if entries or result[event_id]["history_state"] == "unverified"
                                          else "unrecorded")
        return result
    except Exception:
        return {event_id: {"state": "unavailable", "count": 0, "items": [],
                           "history_state": "unavailable", "source": src} for event_id in event_ids}


def _event_rows(conn: sqlite3.Connection, scope: str, event_ids: list[str]) -> tuple[dict[str, sqlite3.Row], str]:
    if not event_ids:
        return {}, "read"
    try:
        if not _has_table(conn, "companion_event_fifo"):
            return {}, "unavailable"
        if len(event_ids) > 180:
            return {}, "unavailable"
        marks = ",".join("?" for _ in event_ids)
        rows = conn.execute(f"""SELECT event_id,run_id,state,execution_state,send_state,created_at,settled_at
            FROM companion_event_fifo WHERE scope=? AND kind='mood_wake' AND event_id IN ({marks})
            ORDER BY seq DESC LIMIT 360""", (scope, *event_ids)).fetchall()
        result: dict[str, sqlite3.Row] = {}
        for row in rows:
            result.setdefault(str(row["event_id"]), row)
        return result, "read"
    except sqlite3.Error:
        return {}, "unavailable"


def _standalone_decisions(conn: sqlite3.Connection, route: dict[str, Any], run: sqlite3.Row,
                          dice_id: str) -> list[dict[str, Any]]:
    """Verify native close decisions even when no transport action row exists.

    The exact task evidence, scope, payload digest and run's time window must
    all agree. These are decisions, not fabricated transport receipts.
    """
    if not _has_table(conn, "nai_brain_outcomes"):
        return []
    scope = {"channel": "private", "session_id": OWNER_SESSION,
             "conversation_id": str(route["master_qq"])}
    rows = conn.execute("""SELECT action_id,action,decision_json,outcome_json,payload_sha256,recorded_at
        FROM nai_brain_outcomes WHERE channel='private' AND session_id=? AND conversation_id=?
        AND recorded_at>=? AND recorded_at<=? AND json_valid(decision_json)
        AND EXISTS (SELECT 1 FROM json_each(decision_json,'$.basis_source_ids') WHERE value=?)
        ORDER BY recorded_at LIMIT 8""", (OWNER_SESSION, str(route["master_qq"]),
            run["created_at"], run["updated_at"], "task-result:" + dice_id)).fetchall()
    verified = []
    for row in rows:
        try:
            decision, outcome = json.loads(row["decision_json"]), json.loads(row["outcome_json"])
            digest = hashlib.sha256(_canonical([scope, _canonical(decision), row["action"],
                                               _canonical(outcome)]).encode("utf-8")).hexdigest()
            expected = {"silent": "silent", "reply": "accepted", "task": "accepted"}.get(row["action"])
            if (digest != row["payload_sha256"] or expected is None or outcome.get("status") != expected
                    or decision.get("choice") != row["action"]
                    or not re.fullmatch(r"act_[0-9a-f]{64}", str(row["action_id"]))
                    or decision.get("willingness") not in _WILLINGNESS
                    or any(not isinstance(decision.get(k), str) or len(decision[k]) > 160 for k in ("attention", "stance"))):
                continue
            verified.append({"choice": decision["choice"], "attention": decision["attention"],
                             "stance": decision["stance"], "willingness": decision["willingness"],
                             "recorded_at": row["recorded_at"], "source": "same-task-scoped-brain-outcome"})
        except (ValueError, TypeError, KeyError):
            continue
    return verified


def _actions_for_event(profile: Path, route: dict[str, Any], event: sqlite3.Row | None,
                       dice_id: str, fifo_state: str) -> dict[str, Any]:
    src = _source("accepted-ledger.sqlite", "visible_agent_runs/actions + nai_brain_outcomes")
    if event is None:
        return {"state": "unrecorded" if fifo_state != "unavailable" else "unavailable", "source": src}
    run_id = event["run_id"]
    if not isinstance(run_id, str) or not run_id:
        return {"state": "unknown" if event["state"] in {"queued", "running", "claimed"} else "unrecorded", "source": src}
    path = profile / "qq-worker-state" / "accepted-ledger.sqlite"
    try:
        with closing(_safe_db(path)) as conn:
            if not _has_table(conn, "visible_agent_runs"):
                return {"state": "unavailable", "source": src}
            run_cols = _columns(conn, "visible_agent_runs")
            if not {"run_id", "task_ref", "source", "route", "status", "delivery_status", "created_at", "updated_at"} <= run_cols:
                return {"state": "unavailable", "source": src}
            run = conn.execute("""SELECT run_id,task_ref,status,delivery_status,created_at,updated_at
                FROM visible_agent_runs WHERE run_id=? AND task_ref=? AND source='qq_private' AND route='owner' LIMIT 1""",
                               (run_id, "task." + dice_id)).fetchone()
            if run is None:
                return {"state": "unrecorded", "run_id": run_id, "source": src}
            if not _has_table(conn, "visible_agent_actions"):
                return {"state": "unrecorded", "run_id": run_id, "source": src}
            action_cols = _columns(conn, "visible_agent_actions")
            if not {"route", "task_ref", "source", "run_id", "action_id", "kind", "status", "turn_closed", "updated_at"} <= action_cols:
                return {"state": "unavailable", "run_id": run_id, "source": src}
            actions = conn.execute("""SELECT action_id,kind,status,turn_closed,updated_at FROM visible_agent_actions
                WHERE route='owner' AND task_ref=? AND source='qq_private' AND run_id=? ORDER BY updated_at LIMIT 8""",
                                   ("task." + dice_id, run_id)).fetchall()
            projected = []
            for action in actions:
                if (not re.fullmatch(r"act_[0-9a-f]{64}", str(action["action_id"]))
                        or action["kind"] not in _ACTION_KINDS_VISIBLE
                        or action["status"] not in _ACTION_STATUSES):
                    continue
                item: dict[str, Any] = {"kind": action["kind"], "status": action["status"],
                                        "turn_closed": bool(action["turn_closed"]), "updated_at": action["updated_at"]}
                if _has_table(conn, "nai_brain_outcomes"):
                    decision = conn.execute("""SELECT decision_json,action,outcome_json,recorded_at,payload_sha256
                        FROM nai_brain_outcomes WHERE channel='private' AND session_id=? AND conversation_id=? AND action_id=? LIMIT 1""",
                                            (OWNER_SESSION, str(route["master_qq"]), action["action_id"])).fetchone()
                    if decision is not None:
                        try:
                            parsed = json.loads(decision["decision_json"])
                            outcome = json.loads(decision["outcome_json"])
                            canonical_scope = {"channel": "private", "session_id": OWNER_SESSION,
                                               "conversation_id": str(route["master_qq"])}
                            digest = hashlib.sha256(_canonical([canonical_scope, _canonical(parsed),
                                                               decision["action"], _canonical(outcome)]).encode("utf-8")).hexdigest()
                            expected_action = "reply" if action["kind"] == "reply" else "silent" if action["kind"] == "close" else None
                            expected_status = "accepted" if action["kind"] == "reply" else "silent" if action["kind"] == "close" else None
                            if (digest == decision["payload_sha256"] and expected_action == decision["action"]
                                    and expected_status == outcome.get("status") and action["status"] == expected_status
                                    and bool(action["turn_closed"]) and parsed.get("choice") in _CHOICES
                                    and parsed.get("willingness") in _WILLINGNESS
                                    and isinstance(parsed.get("attention"), str) and len(parsed["attention"]) <= 160
                                    and isinstance(parsed.get("stance"), str) and len(parsed["stance"]) <= 160
                                    and "task." + dice_id in parsed.get("basis_source_ids", [])):
                                item["decision"] = {"choice": parsed["choice"], "attention": parsed["attention"],
                                                     "stance": parsed["stance"], "willingness": parsed["willingness"],
                                                     "recorded_at": decision["recorded_at"]}
                        except (ValueError, TypeError, KeyError, AttributeError):
                            pass
                projected.append(item)
            failed_run = run["status"] in {"failed", "error", "internal_error", "cancelled"}
            state = "recorded" if projected else "failed" if failed_run else "unrecorded"
            return {"state": state, "run_id": run_id, "run_status": run["status"],
                    "delivery_status": run["delivery_status"], "run_created_at": run["created_at"],
                    "run_updated_at": run["updated_at"], "actions": projected,
                    "decisions": _standalone_decisions(conn, route, run, dice_id), "source": src}
    except (OSError, sqlite3.Error, ValueError):
        return {"state": "unavailable", "run_id": run_id, "source": src}


def _project_runtime(project: Path, profile: Path, day: str, configured: bool | None) -> dict[str, Any]:
    src = "owner runtime descriptor + companion_internal_turns"
    current_day = _day_today()
    if day < current_day:
        return {"state": "historical_day_ended", "version": "companion_internal_turns/v1 (code-derived)",
                "interval_minutes": 10, "rolls_per_slot": 1,
                "retry_policy": {"dice_slot": "duplicate returns existing roll",
                                 "wake_event": "FIFO recovery settles interrupted internal work; it does not replay it",
                                 "attempt_count": "not persisted per dice"},
                "remaining_today": "no", "source": src}
    if day > current_day:
        return {"state": "future_day", "version": "companion_internal_turns/v1 (code-derived)",
                "interval_minutes": 10, "rolls_per_slot": 1,
                "retry_policy": {"dice_slot": "duplicate returns existing roll",
                                 "wake_event": "FIFO recovery settles interrupted internal work; it does not replay it",
                                 "attempt_count": "not persisted per dice"},
                "remaining_today": "unknown", "source": src}
    if configured is False:
        return {"state": "disabled", "version": "companion_internal_turns/v1 (code-derived)",
                "interval_minutes": 10, "rolls_per_slot": 1,
                "retry_policy": {"dice_slot": "duplicate returns existing roll",
                                 "wake_event": "FIFO recovery settles interrupted internal work; it does not replay it",
                                 "attempt_count": "not persisted per dice"},
                "remaining_today": "no", "source": src}
    try:
        status = _personal_runtime_field(profile, "")
        if status.get("state") != "running":
            return {"state": "unknown", "version": "companion_internal_turns/v1 (code-derived)",
                    "interval_minutes": 10, "rolls_per_slot": 1,
                    "retry_policy": {"dice_slot": "duplicate returns existing roll",
                                     "wake_event": "FIFO recovery settles interrupted internal work; it does not replay it",
                                     "attempt_count": "not persisted per dice"},
                    "remaining_today": "unknown", "source": src}
        at = status.get("next_slot_at")
        if not isinstance(at, str):
            reason = status.get("reason")
            if reason == "heartbeat_disabled":
                state, remaining = "disabled", "no"
            elif reason in {"paused", "heartbeat_paused"}:
                state, remaining = "paused", "no"
            elif reason == "waiting_rules":
                state, remaining = "waiting_rules", "unknown"
            else:
                state, remaining = "unknown", "unknown"
            return {"state": state, "version": "companion_internal_turns/v1 (code-derived)",
                    "interval_minutes": 10, "rolls_per_slot": 1,
                    "retry_policy": {"dice_slot": "duplicate returns existing roll",
                                     "wake_event": "FIFO recovery settles interrupted internal work; it does not replay it",
                                     "attempt_count": "not persisted per dice"},
                    "availability": state, "remaining_today": remaining,
                    "reason": str(reason or "no_next_slot_recorded"), "source": src}
        parsed = datetime.fromisoformat(at.replace("Z", "+00:00"))
        shanghai_day = parsed.astimezone(_UTC8).date().isoformat()
        return {"state": "scheduled", "version": "companion_internal_turns/v1 (code-derived)",
                "interval_minutes": 10, "rolls_per_slot": 1,
                "retry_policy": {"dice_slot": "duplicate returns existing roll",
                                 "wake_event": "FIFO recovery settles interrupted internal work; it does not replay it",
                                 "attempt_count": "not persisted per dice"},
                "next_slot_at": at, "remaining_today": "yes" if shanghai_day == day else "no",
                "source": src}
    except Exception:
        return {"state": "unavailable", "version": "companion_internal_turns/v1 (code-derived)",
                "interval_minutes": 10, "rolls_per_slot": 1,
                "retry_policy": {"dice_slot": "duplicate returns existing roll",
                                 "wake_event": "FIFO recovery settles interrupted internal work; it does not replay it",
                                 "attempt_count": "not persisted per dice"},
                "remaining_today": "unknown", "source": src}


def _day_grid(day: str, rolls: list[dict[str, Any]], rules: dict[str, Any], *,
              now: datetime | None = None, readable: bool = True) -> dict[str, Any]:
    """Scheduled opportunities, never synthetic dice or inferred wake events."""
    start = datetime.combine(date.fromisoformat(day), datetime.min.time(), _UTC8)
    now = now or datetime.now(_UTC8)
    by_slot: dict[int, list[str]] = {}
    unmatched = 0
    for roll in rolls:
        try:
            at = datetime.fromisoformat(roll["slot_start"].replace("Z", "+00:00"))
            if at.tzinfo is None:
                raise ValueError("timezone_required")
            seconds = (at - start).total_seconds()
            if seconds < 0 or seconds >= 86400 or seconds % 600:
                raise ValueError("not_a_day_slot")
            by_slot.setdefault(int(seconds // 600), []).append(roll["dice_id"])
        except (ValueError, TypeError, KeyError, AttributeError):
            unmatched += 1
    slots = []
    for i in range(144):
        at = start + timedelta(minutes=i * 10)
        ids = by_slot.get(i, [])
        state = ("conflict" if len(ids) > 1 else "recorded" if ids else
                 "future" if at > now else "missing" if readable else "unavailable")
        slots.append({"index": i, "at": at.isoformat(), "state": state, "dice_ids": ids})
    rates = {}
    for rule in [*rules.get("history", []), rules]:
        points = rule.get("points")
        if (type(rule.get("version")) is int and isinstance(points, list)
                and all(type(p) is int and 2 <= p <= 19 for p in points)
                and len(set(points)) == len(points)):
            rates[rule["version"]] = (len(points) + 2) / 20
    unknown = sum(roll.get("rules_version") not in rates for roll in rolls)
    current = rates.get(rules.get("version")) if rules.get("state") == "recorded" else None
    return {"interval_minutes": 10, "planned_opportunities": 144,
            "schedule_basis": "companion_internal_turns/v1: UTC-aligned ten-minute slots",
            "slots": slots, "saved_rolls": len(rolls), "unmatched_rolls": unmatched,
            "wake_hits": sum(roll.get("woke") is True for roll in rolls),
            "expectation": {
                "saved_rolls_expected_hits": None if unknown else round(sum(rates[r["rules_version"]] for r in rolls), 4),
                "unknown_rule_rolls": unknown,
                "current_rule_full_day_expected_hits": None if current is None else round(144 * current, 4),
                "full_day_condition": "仅假设全天144次均投出且始终使用当前规则；不是当天实际唤醒次数或历史规则统计"},
            "missing_meaning": "该时段没有已保存投点，不等于奈没有醒来"}


def wake_history(project: str | Path, profile: str | Path, day: str | None = None) -> tuple[int, dict[str, Any]]:
    """Return one Shanghai calendar day's persisted rules, natural rolls and exact-owner outcomes.

    This function opens all SQLite databases read-only and does not initialize schemas,
    enqueue events, trigger dice, or mutate runtime state.
    """
    schema = "nai-wake-history-v1"
    try:
        project_path, profile_path = Path(project).resolve(), Path(profile).resolve()
        if project_path != PROJECT_ROOT.resolve() or profile_path != PROFILE_ROOT.resolve():
            return 403, {"schema": schema, "status": "unavailable", "timezone": _TIMEZONE,
                         "error": "owner_scope_mismatch"}
    except (OSError, TypeError, ValueError):
        return 403, {"schema": schema, "status": "unavailable", "timezone": _TIMEZONE,
                     "error": "owner_scope_mismatch"}
    target_day = _day_today() if day is None else day
    if not _valid_day(target_day):
        return 400, {"schema": schema, "status": "unavailable", "timezone": _TIMEZONE,
                     "error": "day_invalid"}
    errors: list[str] = []
    configured: bool | None = None
    try:
        flag = profile_path / "daily-mood.json"
        if flag.is_symlink() or not flag.is_file():
            errors.append("daily_mood_config_unavailable")
        else:
            value = json.loads(flag.read_text(encoding="utf-8"))
            configured = value.get("enabled") if isinstance(value, dict) and type(value.get("enabled")) is bool else None
            if configured is None:
                errors.append("daily_mood_config_invalid")
    except (OSError, ValueError, TypeError):
        errors.append("daily_mood_config_unavailable")
    try:
        route = _read_status_record(profile_path / "qq-private.json", 65536)
        worker = _read_status_record(profile_path / "worker-private.json", 65536)
        if (route.get("thread_id") != OWNER_SESSION or worker.get("thread_id") != OWNER_SESSION
                or not re.fullmatch(r"[1-9]\d*", str(route.get("master_qq", "")))
                or not re.fullmatch(r"[1-9]\d*", str(route.get("bot_qq", "")))):
            raise ValueError("owner_binding")
    except (OSError, ValueError, TypeError, AttributeError):
        return 403, {"schema": schema, "status": "unavailable", "timezone": _TIMEZONE,
                     "day": target_day, "error": "owner_binding_unavailable"}

    event_db_path = profile_path / "qq-worker-state" / "companion-events.sqlite"
    rules: dict[str, Any]
    rolls: list[dict[str, Any]] = []
    fifo_map: dict[str, sqlite3.Row] = {}
    fifo_read = "unavailable"
    event_conn: sqlite3.Connection | None = None
    try:
        event_conn = _safe_db(event_db_path)
        if not _has_table(event_conn, "companion_daily_mood") or not _has_table(event_conn, "companion_mood_dice"):
            raise sqlite3.OperationalError("mood_schema_unavailable")
        mood_cols = _columns(event_conn, "companion_daily_mood")
        dice_cols = _columns(event_conn, "companion_mood_dice")
        if not {"persona_id", "local_date", "card_id", "initial_mood", "current_mood", "version",
                "rules_json", "rules_status", "rules_fallback", "rules_version", "rules_reason", "updated_at"} <= mood_cols:
            raise sqlite3.OperationalError("mood_schema_unavailable")
        needed_dice = {"dice_id", "persona_id", "local_date", "slot_id", "slot_start", "point", "outcome",
                       "before_mood", "after_mood", "mood_version", "event_id", "created_at"}
        if not needed_dice <= dice_cols:
            raise sqlite3.OperationalError("dice_schema_unavailable")
        history_column = "rules_history_json" if "rules_history_json" in mood_cols else "'[]'"
        upgrade_column = "rules_upgrade_json" if "rules_upgrade_json" in mood_cols else "NULL"
        mood_row = event_conn.execute(f"""SELECT local_date,card_id,initial_mood,current_mood,version,rules_json,rules_status,
            rules_reason,rules_fallback,rules_version,updated_at,
            {history_column} AS rules_history_json,{upgrade_column} AS rules_upgrade_json
            FROM companion_daily_mood WHERE persona_id='nai' AND local_date=? LIMIT 1""",
                                      (target_day,)).fetchone()
        rules = _project_rules(mood_row, configured)
        rules.update(_rule_versions(mood_row))
        if rules.get("state") == "recorded":
            rules["ordinary_probability"] = len(rules["points"]) / 20
            rules["critical_failure_probability"] = 1 / 20
            rules["critical_success_probability"] = 1 / 20
        dice_version = "rules_version" if "rules_version" in dice_cols else "1"
        rows = event_conn.execute(f"""SELECT dice_id,local_date,slot_id,slot_start,point,outcome,before_mood,
            after_mood,mood_version,event_id,created_at,{dice_version} AS rules_version FROM companion_mood_dice
            WHERE persona_id='nai' AND local_date=? ORDER BY slot_start,created_at LIMIT ?""",
                                  (target_day, _DICE_LIMIT + 1)).fetchall()
        if len(rows) > _DICE_LIMIT:
            errors.append("dice_limit_exceeded")
            rows = rows[:_DICE_LIMIT]
        event_ids = [str(row["event_id"]) for row in rows
                     if isinstance(row["event_id"], str) and row["event_id"].startswith("mood-dice:")]
        scope = f"private-internal:{OWNER_SESSION}:{route['master_qq']}:{route['bot_qq']}"
        fifo_map, fifo_read = _event_rows(event_conn, scope, event_ids)
        agenda_map = _agenda_evidence(project_path, profile_path, route, event_ids)
        if fifo_read != "read":
            errors.append("event_fifo_unavailable")
        for row in rows:
            outcome = row["outcome"] if row["outcome"] in _OUTCOMES else "unknown"
            woke = (outcome in _WAKE_OUTCOMES) if outcome != "unknown" else None
            event_id = row["event_id"] if isinstance(row["event_id"], str) else None
            fifo = fifo_map.get(event_id) if event_id else None
            if woke is False:
                trigger = {"state": "not_created", "created_at": None, "settled_at": None,
                           "execution_state": None, "send_state": "not_started"}
                action = {"state": "not_applicable", "source": _source("accepted-ledger.sqlite", "同trigger brain outcome")}
                agenda = {"state": "not_applicable", "count": 0, "items": [],
                          "source": _source("canonical-learning-catalog", "同trigger last_trigger_id")}
                internal = {"state": "not_applicable", "source": _source("companion-events.sqlite", "companion_wake_internal_results")}
            elif woke is None and not (isinstance(event_id, str) and event_id.startswith("mood-dice:")):
                trigger = {"state": "unknown", "event_id": None, "run_id": None,
                           "execution_state": None, "send_state": "unknown", "created_at": row["created_at"],
                           "settled_at": None, "source": _source("companion-events.sqlite", "骰点行含未知结果")}
                action = {"state": "unknown", "source": _source("accepted-ledger.sqlite", "同trigger brain outcome")}
                agenda = {"state": "unknown", "count": 0, "items": [],
                          "source": _source("canonical-learning-catalog", "同trigger last_trigger_id")}
                internal = {"state": "unknown", "source": _source("companion-events.sqlite", "companion_wake_internal_results")}
            else:
                if fifo is None:
                    outbox_state = "unavailable"
                    try:
                        if _has_table(event_conn, "companion_mood_outbox"):
                            outbox_cols = _columns(event_conn, "companion_mood_outbox")
                            if {"event_id", "persona_id", "kind", "published_at"} <= outbox_cols:
                                outbox = event_conn.execute("SELECT published_at FROM companion_mood_outbox WHERE event_id=? AND persona_id='nai' AND kind='mood_wake' LIMIT 1", (event_id,)).fetchone()
                                outbox_state = "queued" if outbox and outbox["published_at"] is None else "missing" if outbox else "missing"
                    except sqlite3.Error:
                        pass
                    state = "queued" if outbox_state == "queued" else "unknown"
                    trigger = {"state": state, "event_id": event_id, "run_id": None,
                               "execution_state": None, "send_state": "unknown",
                               "created_at": row["created_at"], "settled_at": None,
                               "source": _source("companion-events.sqlite", "companion_event_fifo / companion_mood_outbox")}
                else:
                    state_raw = str(fifo["state"] or "unknown")
                    trigger_state = state_raw if state_raw in {"queued", "running", "settled", "failed", "unknown"} else "unknown"
                    trigger = {"state": trigger_state, "event_id": event_id, "run_id": fifo["run_id"],
                               "execution_state": fifo["execution_state"] if isinstance(fifo["execution_state"], str) and re.fullmatch(r"[a-z_]{1,60}", fifo["execution_state"]) else "unknown",
                               "send_state": fifo["send_state"] if isinstance(fifo["send_state"], str) and re.fullmatch(r"[a-z_]{1,60}", fifo["send_state"]) else "unknown",
                               "created_at": fifo["created_at"], "settled_at": fifo["settled_at"],
                               "source": _source("companion-events.sqlite", "companion_event_fifo exact owner scope")}
                action = _actions_for_event(profile_path, route, fifo, str(row["dice_id"]), fifo_read)
                activity = _project_self_activity(profile_path, route, fifo, str(row["dice_id"]), fifo_read)
                agenda = agenda_map.get(event_id, {"state": "unavailable", "count": 0, "items": []}) if event_id else {"state": "unavailable"}
                internal = _internal_result(event_conn, event_id) if event_id else {"state": "unavailable"}
            if woke is False or woke is None:
                activity = None
            rolls.append({"dice_id": row["dice_id"], "local_date": row["local_date"], "slot_id": row["slot_id"],
                          "slot_start": row["slot_start"], "point": int(row["point"]), "outcome": outcome,
                          "woke": woke, "rules_version": row["rules_version"],
                          "before_mood": row["before_mood"], "after_mood": row["after_mood"],
                          "mood_version": int(row["mood_version"]), "created_at": row["created_at"],
                          "trigger": trigger, "action": action, "internal_result": internal, "agenda": agenda,
                          "activity": activity,
                          "source": _source("companion-events.sqlite", "companion_mood_dice")})
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        errors.append("event_store_unavailable")
        rules = {"state": "unavailable", "configured_enabled": configured, "points": None,
                 "probability": None, "source": _source("companion-events.sqlite", "companion_daily_mood")}
        rolls = []
    finally:
        if event_conn is not None:
            event_conn.close()

    schedule = _project_runtime(project_path, profile_path, target_day, configured)
    if schedule.get("state") == "unavailable":
        errors.append("runtime_schedule_unavailable")
    if not errors:
        status = "recorded" if rules.get("state") == "recorded" or rolls else "unrecorded"
    elif rules.get("state") == "unavailable" and not rolls:
        status = "unavailable"
    else:
        status = "partial"
    return 200, {"schema": schema, "status": status, "timezone": _TIMEZONE, "day": target_day,
                 "rules": rules, "schedule": schedule, "rolls": rolls,
                 "day_grid": _day_grid(target_day, rolls, rules, readable="event_store_unavailable" not in errors),
                 "coverage": {"rules": rules.get("state"), "dice": "recorded" if rolls else "unrecorded" if not errors else "unavailable",
                              "trigger": "unavailable" if fifo_read != "read" else "scoped_fifo_read",
                              "action": "exact-owner-only", "internal_result": "optional-same-trigger-table",
                              "agenda": "same-trigger-canonical-read"},
                 "errors": errors}
