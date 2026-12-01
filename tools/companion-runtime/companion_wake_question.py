"""Safe stdin/stdout CLI for offering verified owner-wake curiosity questions."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any

import companion_growth_store as growth
import companion_own_questions as questions


_MAX_INPUT_BYTES = 16_384
_MAX_CANDIDATES = 8
_ACTION_ID = re.compile(r"act_[a-f0-9]{64}\Z")
_EVENT_ID = re.compile(r"mood-dice:[A-Za-z0-9_-]{1,128}\Z")


def _candidate_action_ids(root: Path, scope: dict[str, Any], event_id: str) -> tuple[str, list[str]]:
    try:
        key, encoded = growth.normalize_scope(scope)
        if scope.get("kind") != "private" or not questions._owner_scope(root, scope):
            return "unavailable", []
        bound = json.loads(encoded)
        if key != questions._scope(scope)[0]:
            return "unavailable", []
        internal_scope = (f"private-internal:{bound['sessionId']}:{bound['conversationId']}:{bound['botId']}")
        events_path = root / "qq-worker-state" / "companion-events.sqlite"
        ledger_path = root / "qq-worker-state" / "accepted-ledger.sqlite"
        with closing(questions._read_only_db(events_path)) as events:
            if not events.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='companion_event_fifo'").fetchone():
                return "unavailable", []
            event = events.execute("""SELECT run_id,state,execution_state FROM companion_event_fifo
                WHERE scope=? AND event_id=? AND kind='mood_wake' LIMIT 2""",
                (internal_scope, event_id)).fetchall()
            if len(event) != 1 or event[0]["state"] != "settled" or event[0]["execution_state"] != "completed":
                return "unavailable", []
            if not isinstance(event[0]["run_id"], str) or not event[0]["run_id"]:
                return "unavailable", []
            if not events.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='companion_mood_dice'").fetchone():
                return "unavailable", []
            dice = events.execute("SELECT dice_id,persona_id FROM companion_mood_dice WHERE event_id=? LIMIT 2",
                                  (event_id,)).fetchall()
            if (len(dice) != 1 or dice[0]["persona_id"] != "nai"
                    or event_id != "mood-dice:" + str(dice[0]["dice_id"])):
                return "unavailable", []
        dice_id = str(dice[0]["dice_id"])
        with closing(questions._read_only_db(ledger_path)) as ledger:
            required = {"visible_agent_runs", "nai_brain_outcomes"}
            tables = {row[0] for row in ledger.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not required <= tables:
                return "unavailable", []
            run = ledger.execute("""SELECT run_id,created_at,updated_at FROM visible_agent_runs
                WHERE run_id=? AND task_ref=? AND source='qq_private' AND route='owner' LIMIT 2""",
                (event[0]["run_id"], "task." + dice_id)).fetchall()
            if len(run) != 1:
                return "unavailable", []
            cols = {row[1] for row in ledger.execute('PRAGMA table_info("nai_brain_outcomes")')}
            if not {"channel", "session_id", "conversation_id", "action_id", "decision_json",
                    "outcome_json", "recorded_at"} <= cols:
                return "unavailable", []
            rows = ledger.execute("""SELECT action_id,decision_json,outcome_json,recorded_at FROM nai_brain_outcomes
                WHERE channel='private' AND session_id=? AND conversation_id=? AND json_valid(decision_json)
                  AND julianday(recorded_at) BETWEEN julianday(?) - (1.0/86400000)
                                                  AND julianday(?) + (1.0/86400000)
                ORDER BY recorded_at DESC""",
                (bound["sessionId"], bound["conversationId"], run[0]["created_at"],
                 run[0]["updated_at"])).fetchall()
        actions = []
        run_start, run_end = questions._utc(run[0]["created_at"]), questions._utc(run[0]["updated_at"])
        for row in rows:
            try:
                recorded_at = questions._utc(row["recorded_at"])
            except ValueError:
                continue
            if not run_start <= recorded_at <= run_end:
                continue
            action_id = row["action_id"]
            if not isinstance(action_id, str) or not _ACTION_ID.fullmatch(action_id):
                continue
            try:
                decision = json.loads(row["decision_json"])
                outcome = json.loads(row["outcome_json"])
            except (TypeError, ValueError):
                continue
            if (not isinstance(decision, dict) or not isinstance(outcome, dict)
                    or not questions._same_turn_source(decision, outcome, run[0]["run_id"], dice_id)):
                continue
            activity = decision.get("self_activity") if isinstance(decision, dict) else None
            if isinstance(activity, dict) and activity.get("kind") == "curiosity":
                actions.append(action_id)
                if len(actions) >= _MAX_CANDIDATES:
                    break
        return "ok", actions
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return "unavailable", []


def run_request(request: Any) -> dict[str, Any]:
    """Process a bounded request without echoing any source or proposal text."""
    if (not isinstance(request, dict) or set(request) != {"profile_root", "scope", "event_id"}
            or not isinstance(request.get("profile_root"), str) or not request["profile_root"].strip()
            or len(request["profile_root"]) > 4096
            or not isinstance(request.get("event_id"), str) or not _EVENT_ID.fullmatch(request["event_id"])
            or not isinstance(request.get("scope"), dict)):
        return {"status": "refused", "candidate_count": 0, "verified_count": 0,
                "offered_count": 0, "existing_count": 0, "question_ids": []}
    try:
        root = Path(request["profile_root"]).resolve(strict=True)
        scope = request["scope"]
        # normalize_scope rejects runtime-only worker fields and requires the
        # exact five-field persistence identity.
        growth.normalize_scope(scope)
    except Exception:
        return {"status": "refused", "candidate_count": 0, "verified_count": 0,
                "offered_count": 0, "existing_count": 0, "question_ids": []}
    discovery_status, actions = _candidate_action_ids(root, scope, request["event_id"])
    base = {"candidate_count": len(actions), "verified_count": 0,
            "offered_count": 0, "existing_count": 0, "question_ids": []}
    if discovery_status != "ok":
        return {"status": "failed", **base}
    if not actions:
        return {"status": "no_curiosity", **base}
    question_ids: list[str] = []
    rejected = 0
    storage_failed = False
    for action_id in actions:
        proof = {"event_id": request["event_id"], "action_id": action_id}
        if questions.resolve_wake_decision(root, scope, proof) is None:
            rejected += 1
            continue
        base["verified_count"] += 1
        try:
            result = questions.offer_wake_curiosity(root, scope, proof)
        except Exception:
            storage_failed = True
            break
        if result.get("status") in {"opened", "merged_source", "exists"}:
            qid = result.get("question_id")
            if isinstance(qid, str) and re.fullmatch(r"[a-f0-9]{32}", qid) and qid not in question_ids:
                question_ids.append(qid)
            if result["status"] in {"opened", "merged_source"}:
                base["offered_count"] += 1
            else:
                base["existing_count"] += 1
            # A wake has one selected self-activity; do not try later stale or
            # superseded decisions once the first verified offer is handled.
            break
        rejected += 1
    base["question_ids"] = question_ids
    if storage_failed:
        status = "failed"
    elif base["offered_count"] or base["existing_count"]:
        status = "recorded"
    elif rejected:
        status = "refused"
    else:
        status = "no_curiosity"
    return {"status": status, **base}


def _recover_candidates(root: Path, scope: dict[str, Any]) -> tuple[str, list[dict[str, str]]]:
    """Find only unregistered, explicitly run-bound curiosity sources for owner wakes."""
    try:
        _key, encoded = growth.normalize_scope(scope)
        if scope.get("kind") != "private" or not questions._owner_scope(root, scope):
            return "refused", []
        bound = json.loads(encoded)
        internal_scope = (f"private-internal:{bound['sessionId']}:{bound['conversationId']}:{bound['botId']}")
        events_path = root / "qq-worker-state" / "companion-events.sqlite"
        ledger_path = root / "qq-worker-state" / "accepted-ledger.sqlite"
        registered = questions.list_registered_wake_decisions(root, scope)
        if registered.get("status") not in {"ok", "empty"}:
            return "failed", []
        registered_keys = {(row["event_id"], row["action_id"], row["source_hash"])
                           for row in registered["items"]}
        with closing(questions._read_only_db(events_path)) as events:
            tables = {row[0] for row in events.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"companion_event_fifo", "companion_mood_dice"} <= tables:
                return "failed", []
            fifo_columns = {row[1] for row in events.execute('PRAGMA table_info("companion_event_fifo")')}
            dice_columns = {row[1] for row in events.execute('PRAGMA table_info("companion_mood_dice")')}
            if (not {"seq", "scope", "event_id", "kind", "run_id", "state", "execution_state"} <= fifo_columns
                    or not {"dice_id", "persona_id", "event_id"} <= dice_columns):
                return "failed", []
            wakes = events.execute("""SELECT e.seq,e.event_id,e.run_id,d.dice_id
                FROM companion_event_fifo e JOIN companion_mood_dice d ON d.event_id=e.event_id
                WHERE e.scope=? AND e.kind='mood_wake' AND e.state='settled' AND e.execution_state='completed'
                  AND e.run_id IS NOT NULL AND d.persona_id='nai'
                ORDER BY e.seq""", (internal_scope,)).fetchall()
        found: list[dict[str, str]] = []
        seen: set[tuple[str, str, str]] = set(registered_keys)
        with closing(questions._read_only_db(ledger_path)) as ledger:
            tables = {row[0] for row in ledger.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"visible_agent_runs", "nai_brain_outcomes"} <= tables:
                return "failed", []
            outcome_columns = {row[1] for row in ledger.execute('PRAGMA table_info("nai_brain_outcomes")')}
            if not {"channel", "session_id", "conversation_id", "action_id", "decision_json",
                    "outcome_json", "recorded_at"} <= outcome_columns:
                return "failed", []
            for wake in wakes:
                dice_id = str(wake["dice_id"])
                if wake["event_id"] != "mood-dice:" + dice_id:
                    continue
                runs = ledger.execute("""SELECT run_id,created_at,updated_at FROM visible_agent_runs
                    WHERE run_id=? AND task_ref=? AND source='qq_private' AND route='owner' LIMIT 2""",
                    (wake["run_id"], "task." + dice_id)).fetchall()
                if len(runs) != 1:
                    continue
                run = runs[0]
                rows = ledger.execute("""SELECT action_id,decision_json,outcome_json,recorded_at
                    FROM nai_brain_outcomes WHERE channel='private' AND session_id=? AND conversation_id=?
                      AND json_valid(decision_json) AND json_valid(outcome_json)
                      AND json_extract(outcome_json,'$.runId')=?
                      AND json_extract(outcome_json,'$.sourceTaskRef')=?
                      AND julianday(recorded_at) BETWEEN julianday(?) - (1.0/86400000)
                                                      AND julianday(?) + (1.0/86400000)
                    ORDER BY recorded_at""",
                    (bound["sessionId"], bound["conversationId"], wake["run_id"], "task." + dice_id,
                     run["created_at"], run["updated_at"])).fetchall()
                run_start, run_end = questions._utc(run["created_at"]), questions._utc(run["updated_at"])
                for row in rows:
                    try:
                        if not run_start <= questions._utc(row["recorded_at"]) <= run_end:
                            continue
                        decision = json.loads(row["decision_json"])
                        outcome = json.loads(row["outcome_json"])
                    except (TypeError, ValueError):
                        continue
                    action_id = row["action_id"]
                    activity = decision.get("self_activity") if isinstance(decision, dict) else None
                    if (not isinstance(action_id, str) or not _ACTION_ID.fullmatch(action_id)
                            or not isinstance(activity, dict) or activity.get("kind") != "curiosity"):
                        continue
                    verified = questions.resolve_wake_decision(root, scope,
                        {"event_id": wake["event_id"], "action_id": action_id})
                    if verified is None:
                        continue
                    identity = (wake["event_id"], action_id, verified["source_hash"])
                    if identity in seen:
                        continue
                    seen.add(identity)
                    found.append({"event_id": wake["event_id"], "action_id": action_id,
                                  "source_hash": verified["source_hash"]})
                    if len(found) >= 21:
                        return "ok", found
        return "ok", found
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return "failed", []


def recover_request(request: Any) -> dict[str, Any]:
    """Idempotently recover unregistered curiosity offers after a settled wake."""
    if (not isinstance(request, dict) or set(request) != {"profile_root", "scope"}
            or not isinstance(request.get("profile_root"), str) or not request["profile_root"].strip()
            or len(request["profile_root"]) > 4096 or not isinstance(request.get("scope"), dict)):
        return {"status": "refused", "candidate_count": 0, "processed_count": 0,
                "recorded_count": 0, "existing_count": 0, "refused_count": 0,
                "failed_count": 0, "question_ids": [], "has_more": False}
    try:
        root = Path(request["profile_root"]).resolve(strict=True)
        scope = request["scope"]
        growth.normalize_scope(scope)
    except Exception:
        return {"status": "refused", "candidate_count": 0, "processed_count": 0,
                "recorded_count": 0, "existing_count": 0, "refused_count": 0,
                "failed_count": 0, "question_ids": [], "has_more": False}
    scan_status, candidates = _recover_candidates(root, scope)
    result = {"candidate_count": min(len(candidates), 21), "processed_count": 0,
              "recorded_count": 0, "existing_count": 0, "refused_count": 0,
              "failed_count": 0, "question_ids": [], "has_more": len(candidates) > 20}
    if scan_status != "ok":
        result["status"] = "refused" if scan_status == "refused" else "failed"
        result["refused_count"] = 1 if scan_status == "refused" else 0
        result["failed_count"] = 0 if scan_status == "refused" else 1
        return result
    for candidate in candidates[:20]:
        result["processed_count"] += 1
        proof = {"event_id": candidate["event_id"], "action_id": candidate["action_id"]}
        try:
            stored = questions.offer_wake_curiosity(root, scope, proof)
        except Exception:
            result["failed_count"] += 1
            result["has_more"] = True
            break
        if stored.get("status") in {"opened", "merged_source", "exists"}:
            question_id = stored.get("question_id")
            if isinstance(question_id, str) and re.fullmatch(r"[a-f0-9]{32}", question_id) and question_id not in result["question_ids"]:
                result["question_ids"].append(question_id)
            if stored["status"] in {"opened", "merged_source"}:
                result["recorded_count"] += 1
            else:
                result["existing_count"] += 1
        else:
            result["refused_count"] += 1
    if result["failed_count"]:
        result["status"] = "failed" if not result["recorded_count"] else "partial"
    elif result["has_more"] or result["refused_count"]:
        result["status"] = "partial"
    elif result["recorded_count"] or result["existing_count"]:
        result["status"] = "recorded"
    else:
        result["status"] = "no_pending"
    return result


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    recovering = bool(argv and argv[0] == "--recover")
    try:
        if recovering and len(argv) == 3 and argv[1] == "--payload":
            raw = argv[2].encode("utf-8")
        elif recovering and len(argv) == 1:
            raw = sys.stdin.buffer.read(_MAX_INPUT_BYTES + 1)
        elif len(argv) == 2 and argv[0] == "--payload":
            raw = argv[1].encode("utf-8")
        elif not argv:
            raw = sys.stdin.buffer.read(_MAX_INPUT_BYTES + 1)
        else:
            raw = b""
            raise ValueError("input_invalid")
        if len(raw) > _MAX_INPUT_BYTES:
            result = recover_request(None) if recovering else run_request(None)
        else:
            payload = json.loads(raw.decode("utf-8"))
            result = recover_request(payload) if recovering else run_request(payload)
    except Exception:
        result = recover_request(None) if recovering else run_request(None)
    sys.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    # The JSON status is the contract; keep process success independent of a
    # bounded domain outcome so the worker can always settle its task with it.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
