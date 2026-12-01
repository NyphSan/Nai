"""Private owner suggestions attached to an existing question, never work requests.

The existing question history stores suggestions. Processing is projected only
from hash-verified, finished results of the original scoped learning agenda.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import companion_own_questions as questions

MAX_CLUES = 10
MAX_TEXT = 600


def _hash(value: Any) -> str:
    return hashlib.sha256(questions._json(value).encode("utf-8")).hexdigest()


def _question(conn, key, question_id, revision):
    if (not isinstance(question_id, str) or not questions._ID.fullmatch(question_id)
            or type(revision) is not int or revision < 1):
        raise ValueError("question_identity_invalid")
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (questions.QUESTIONS,)).fetchone():
        raise ValueError("question_not_found")
    row = conn.execute(f"SELECT revision,state FROM {questions.QUESTIONS} WHERE scope_key=? AND question_id=?",
                       (key, question_id)).fetchone()
    if row is None:
        raise ValueError("question_not_found")
    if row[0] != revision:
        raise ValueError("question_revision_conflict")
    return row[1]


def _entries(conn, key, question_id, revision):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (questions.HISTORY,)).fetchone():
        return []
    rows = conn.execute(f"SELECT event_json,payload_hash FROM {questions.HISTORY} "
        "WHERE scope_key=? AND question_id=? AND revision<=? AND action_id LIKE 'clue:%' "
        "ORDER BY created_at,action_id LIMIT ?", (key, question_id, revision, MAX_CLUES + 1)).fetchall()
    result = []
    for raw, digest in rows:
        try:
            item = json.loads(raw)
        except (TypeError, ValueError):
            raise ValueError("clue_history_unverified") from None
        if (not isinstance(item, dict) or set(item) != {"kind", "clue_id", "question_id", "revision", "text", "created_at"}
                or _hash(item) != digest or item.get("kind") != "owner_clue"
                or item.get("question_id") != question_id or type(item.get("revision")) is not int
                or not 1 <= item["revision"] <= revision
                or not isinstance(item.get("text"), str) or not 1 <= len(item["text"]) <= MAX_TEXT
                or not isinstance(item.get("created_at"), str)
                or not isinstance(item.get("clue_id"), str) or not questions._ID.fullmatch(item["clue_id"])
                or item["clue_id"] != _hash([key, question_id, item["revision"], item["text"]])[:32]):
            raise ValueError("clue_history_unverified")
        result.append({**item, "clue_hash": digest})
    return result


def _connect(root, scope, *, write=False):
    path = Path(root).resolve(strict=True)
    key, encoded = questions._scope(scope)
    conn = (questions.growth.open_growth_store(path) if write else
            questions.catalog._connect_readonly(questions.catalog._database_path(path, create=False)))
    try:
        questions._registered(conn, key, encoded)
        return conn, key
    except Exception:
        conn.close()
        raise


def save_clue(root, scope, question_id, revision, text, request_id, *, now=None):
    if (not isinstance(text, str) or not 1 <= len(text.strip()) <= MAX_TEXT
            or any(ord(char) < 32 and char not in "\n\t" for char in text)):
        raise ValueError("clue_text_invalid")
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", request_id):
        raise ValueError("clue_request_id_invalid")
    text = text.strip()
    conn, key = _connect(root, scope, write=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if _question(conn, key, question_id, revision) not in {"open", "partial", "put_aside"}:
            raise ValueError("question_not_open")
        action_id = "clue-request:" + _hash([key, question_id, revision, request_id])
        entries = _entries(conn, key, question_id, revision)
        previous = conn.execute(f"SELECT event_json,payload_hash FROM {questions.HISTORY} WHERE scope_key=? AND action_id=?",
                                (key, action_id)).fetchone()
        if previous:
            previous_event = json.loads(previous[0])
            if _hash(previous_event) != previous[1]:
                raise ValueError("clue_history_unverified")
            if previous_event.get("text") != text:
                raise ValueError("clue_request_conflict")
            conn.commit()
            return {"status": "duplicate", "clue_id": previous_event["clue_id"]}
        duplicate = next((entry for entry in entries if entry["text"] == text), None)
        if duplicate:
            request_event = {"kind": "owner_clue_request", "clue_id": duplicate["clue_id"], "text": text}
            conn.execute(f"INSERT INTO {questions.HISTORY} VALUES(?,?,?,?,?,?,?)",
                (key, action_id, question_id, revision, _hash(request_event), questions._json(request_event),
                 questions._stamp(now)))
            conn.commit()
            return {"status": "duplicate", "clue_id": duplicate["clue_id"]}
        if len(entries) >= MAX_CLUES:
            raise ValueError("clue_limit_reached")
        item = {"kind": "owner_clue", "clue_id": _hash([key, question_id, revision, text])[:32],
                "question_id": question_id, "revision": revision, "text": text,
                "created_at": questions._stamp(now)}
        conn.execute(f"INSERT INTO {questions.HISTORY} VALUES(?,?,?,?,?,?,?)",
                     (key, "clue:" + item["clue_id"], question_id, revision, _hash(item), questions._json(item), item["created_at"]))
        request_event = {"kind": "owner_clue_request", "clue_id": item["clue_id"], "text": text}
        conn.execute(f"INSERT INTO {questions.HISTORY} VALUES(?,?,?,?,?,?,?)",
            (key, action_id, question_id, revision, _hash(request_event), questions._json(request_event), item["created_at"]))
        conn.commit()
        return {"status": "saved", "clue_id": item["clue_id"]}
    finally:
        conn.close()


def validate_decisions(decisions, entries):
    """Validate explicit model choices; merely seeing a clue is not adoption."""
    if decisions is None:
        return []
    if not isinstance(decisions, list) or len(decisions) > MAX_CLUES:
        raise ValueError("clue_decision_invalid")
    by_id = {entry["clue_id"]: entry for entry in entries}
    result, seen = [], set()
    for item in decisions:
        if (not isinstance(item, dict) or set(item) != {"clue_id", "outcome", "reason"}
                or not isinstance(item.get("clue_id"), str) or item["clue_id"] not in by_id
                or item["clue_id"] in seen or not isinstance(item.get("outcome"), str)
                or item["outcome"] not in {"adopted", "deferred"}
                or not isinstance(item.get("reason"), str) or not 1 <= len(item["reason"].strip()) <= 240):
            raise ValueError("clue_decision_invalid")
        seen.add(item["clue_id"])
        result.append({**item, "reason": item["reason"].strip(),
                       "clue_hash": by_id[item["clue_id"]]["clue_hash"]})
    return result


def verify_stored_decisions(root, scope, question_id, revision, decisions):
    conn, key = _connect(root, scope)
    try:
        _question(conn, key, question_id, revision)
        entries = _entries(conn, key, question_id, revision)
        if not isinstance(decisions, list):
            raise ValueError("clue_decision_invalid")
        without_hash = [{key: value for key, value in item.items() if key != "clue_hash"}
                        for item in decisions if isinstance(item, dict)]
        if validate_decisions(without_hash, entries) != decisions:
            raise ValueError("clue_decision_unverified")
    finally:
        conn.close()


def list_clues(root, scope, question_id, revision):
    conn, key = _connect(root, scope)
    try:
        _question(conn, key, question_id, revision)
        entries = _entries(conn, key, question_id, revision)
        if not entries:
            return []
        # Exact scoped SQL avoids a global agenda LIMIT hiding older decisions.
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"agenda_id", "result_json", "result_hash", "updated_at", "started_at", "last_trigger_id",
                    "scope_key", "question_id", "question_revision", "status"}
        columns = {row[1] for row in conn.execute("PRAGMA table_info(companion_learning_agenda)")}
        rows = (conn.execute("SELECT agenda_id,result_json,result_hash,updated_at,started_at,last_trigger_id,question_revision "
                "FROM companion_learning_agenda WHERE scope_key=? AND question_id=? AND question_revision<=? "
                "AND status IN ('learned','no_learning') ORDER BY updated_at,agenda_id",
                (key, question_id, revision)).fetchall()
                if "companion_learning_agenda" in tables and required.issubset(columns) else [])
        decisions = {}
        for agenda_id, raw, digest, stamp, started, trigger, result_revision in rows:
            try:
                value = json.loads(raw)
                choices = value.get("question_clue_decisions")
                if (not started or not trigger or _hash(value) != digest
                        or value.get("status") not in {"learned", "no_learning"}
                        or value.get("question_id") != question_id or value.get("question_revision") != result_revision
                        or not isinstance(choices, list)):
                    continue
                normalized = validate_decisions([{k: v for k, v in item.items() if k != "clue_hash"}
                                                for item in choices], entries)
                if normalized != choices:
                    continue
                for item in choices:
                    decisions.setdefault(item["clue_id"], {**item, "agenda_id": agenda_id, "decided_at": stamp,
                                                         "question_revision": result_revision})
            except (ValueError, TypeError, AttributeError):
                continue
        return [{**entry, "status": decisions.get(entry["clue_id"], {}).get("outcome", "pending"),
                 "decision": decisions.get(entry["clue_id"])} for entry in entries]
    finally:
        conn.close()


def pending_clues(root, scope, question_id, revision):
    return [entry for entry in list_clues(root, scope, question_id, revision) if entry["status"] == "pending"]


def review_clue(root, scope, item, *, decider, lease_guard):
    """One existing wake/agenda lease evaluates one suggestion without a reader."""
    import companion_daily_learning as daily
    from companion_brain import build_brain_context
    qid, revision = item.get("question_id"), item.get("question_revision")
    identity = {"question_id": qid, "question_revision": revision}
    if not lease_guard():
        return {"status": "superseded", "reason": "agenda_lease_lost", **identity}
    entries = [entry for entry in pending_clues(root, scope, qid, revision)
               if item.get("source_id") == "question-clue:" + entry["clue_id"]
               and item.get("source_hash") == entry["clue_hash"]]
    current = next((value for value in questions.list_questions(root, scope, limit=100)["items"]
                    if value["question_id"] == qid and value["revision"] == revision), None)
    if len(entries) != 1 or not current or current["state"] not in {"open", "partial", "put_aside"}:
        return {"status": "superseded", "reason": "clue_no_longer_pending", **identity}
    scene = {"channel": scope["kind"], "session_id": scope["sessionId"],
             "conversation_id": scope["conversationId"], "brain_mode": "learning"}
    context = build_brain_context(scene,
        sources=[{"source_id": "own-question:" + qid, "kind": "learning_seed", "owner": "nai",
                  "attribution": "existing_question", "text": current["question"], "temporal": "current",
                  "scope": {k: scene[k] for k in ("channel", "session_id", "conversation_id")}}],
        contract={"choices": ["continue_learning", "stop_learning"],
                  "constraints": {"mandatory_receipt": False, "explicit_request": False,
                                  "urgent": False, "direct_question": False}})
    prompt = {**identity, "question": current["question"], "question_unknown": current["unknown"],
              "question_state": current["state"], "action_kind": "question_clue_review",
              "content": "", "links": [], "brain_context": context,
              "owner_question_clues": [{"clue_id": entry["clue_id"], "text": entry["text"],
                                         "source": "private_owner_suggestion"} for entry in entries]}
    if current["state"] == "put_aside":
        previous = next((row.get("finding") for row in reversed(current.get("findings", []))
                         if isinstance(row, dict) and row.get("action") == "put_aside"), None)
        prompt["previous_put_aside_reason"] = previous or "原题记为暂放，未提供原理由。"
        prompt["why_care"] = current["why_care"]
    try:
        reflection = decider(prompt)
    except Exception as error:
        return {"status": "failed", "reason": "model_execution_failed",
                "model_failure": daily._safe_model_failure(error), **identity}
    if not lease_guard():
        return {"status": "superseded", "reason": "agenda_lease_lost", **identity}
    decision = (daily._learning_brain_decision(reflection, prompt["brain_context"], current["question"],
                                             allow_legacy=False) if isinstance(reflection, dict) else None)
    if decision is None:
        return {"status": "failed", "reason": "brain_decision_invalid", **identity}
    try:
        choices = validate_decisions(reflection.get("question_clue_decisions"), entries)
        if len(choices) != 1:
            raise ValueError("clue_decision_missing")
    except ValueError:
        return {"status": "failed", "reason": "clue_decision_invalid", **identity}
    reconsideration = None
    if current["state"] == "put_aside":
        raw_choice = reflection.get("question_reconsideration")
        if (not isinstance(raw_choice, dict) or set(raw_choice) != {"choice", "reason"}
                or not isinstance(raw_choice.get("choice"), str)
                or raw_choice["choice"] not in {"resume", "keep_put_aside"}
                or not isinstance(raw_choice.get("reason"), str) or not 1 <= len(raw_choice["reason"].strip()) <= 240
                or decision["choice"] != ("continue_learning" if raw_choice["choice"] == "resume" else "stop_learning")
                or raw_choice["choice"] == "resume" and choices[0]["outcome"] != "adopted"):
            return {"status": "failed", "reason": "question_reconsideration_invalid", **identity}
        reconsideration = {**raw_choice, "brain_choice": decision["choice"]}
    elif reflection.get("question_reconsideration") is not None:
        return {"status": "failed", "reason": "question_reconsideration_unbound", **identity}
    return {"status": "no_learning", "reason": "clue_reviewed", **identity,
            "question_clue_decisions": choices,
            **({"question_reconsideration": reconsideration} if reconsideration is not None else {})}
