"""A bounded autonomous revisit of a real unresolved reading, in the old agenda.

One decision is allowed per immutable reading basis. Time does not create new
evidence, learning, an answer, or permanent interest.
"""
from __future__ import annotations

from datetime import timedelta
import hashlib
import json
import re
from pathlib import Path

import companion_own_questions as own

MIN_INTERVAL = timedelta(hours=24)
ACTION = "question_revisit"
QUESTION_REVISIT_RELEASED = True


def _hash(value):
    return hashlib.sha256(own._json(value).encode("utf-8")).hexdigest()


def validate_revisit(value):
    fields = {"outcome", "reason", "next_angle", "waiting_for", "read_agenda_ids"}
    if (not isinstance(value, dict) or set(value) != fields
            or not isinstance(value.get("outcome"), str)
            or value["outcome"] not in {"wait_for_evidence", "put_aside", "fade"}
            or any(not isinstance(value.get(key), str) or len(value[key]) > bound
                   for key, bound in (("reason", 240), ("next_angle", 300), ("waiting_for", 300)))
            or not value["reason"].strip()
            or value["outcome"] == "wait_for_evidence" and not value["waiting_for"].strip()
            or not isinstance(value.get("read_agenda_ids"), list) or not 1 <= len(value["read_agenda_ids"]) <= 6
            or any(not isinstance(item, str) or not re.fullmatch(r"[a-f0-9]{32}", item)
                   for item in value["read_agenda_ids"])
            or len(set(value["read_agenda_ids"])) != len(value["read_agenda_ids"])):
        raise ValueError("question_revisit_invalid")
    return value


def _read_rows(conn, key, qid, revision, *, include_put_aside=False):
    rows = conn.execute("SELECT agenda_id,url,result_json,result_hash,updated_at,started_at,last_trigger_id "
        "FROM companion_learning_agenda WHERE scope_key=? AND question_id=? AND question_revision=? "
        "AND action_kind='public_read' AND status IN ('learned','no_learning') "
        "ORDER BY updated_at DESC,agenda_id LIMIT 6", (key, qid, revision)).fetchall()
    reads = []
    for identity, url, raw, digest, stamp, started, trigger in rows:
        try:
            value = json.loads(raw)
            if (not isinstance(value, dict) or _hash(value) != digest or not started or not trigger
                    or value.get("status") not in {"learned", "no_learning"}
                    or value.get("question_id") != qid or value.get("question_revision") != revision
                    or value.get("question_progress") not in ({"open", "partial", "put_aside"}
                                                              if include_put_aside else {"open", "partial"})
                    or value.get("source") != url or not isinstance(url, str) or not url.startswith("https://")
                    or not isinstance(value.get("source_sha256"), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", value["source_sha256"])):
                continue
            own._stamp(stamp)
            reads.append({"agenda_id": identity, "result_hash": digest, "source": url,
                "source_sha256": value["source_sha256"], "recorded_at": stamp,
                "finding": value.get("question_finding"), "quote": value.get("question_quote"),
                "remaining_unknown": value.get("remaining_unknown"), "reason": value.get("reason")})
        except (ValueError, TypeError):
            continue
    return reads


def _records(conn, key, qid, revision):
    rows = conn.execute("SELECT agenda_id,result_json,result_hash,updated_at,started_at,last_trigger_id,source_hash "
        "FROM companion_learning_agenda WHERE scope_key=? AND question_id=? AND question_revision=? "
        "AND action_kind=? AND status='no_learning' ORDER BY updated_at DESC,agenda_id",
        (key, qid, revision, ACTION)).fetchall()
    records = []
    for identity, raw, digest, stamp, started, trigger, basis_hash in rows:
        try:
            value = json.loads(raw)
            if (not isinstance(value, dict) or _hash(value) != digest or not started or not trigger
                    or value.get("status") != "no_learning" or value.get("reason") != "question_revisited"
                    or value.get("question_id") != qid or value.get("question_revision") != revision):
                continue
            decision = validate_revisit(value.get("question_revisit"))
            own._stamp(stamp)
            # The result's original read pointers must still be real, exact
            # scoped rows. Later reads need not invalidate this historical choice.
            for read_id in decision["read_agenda_ids"]:
                row = conn.execute("SELECT result_json,result_hash FROM companion_learning_agenda "
                    "WHERE scope_key=? AND agenda_id=? AND question_id=? AND question_revision=? "
                    "AND action_kind='public_read' AND status IN ('learned','no_learning')",
                    (key, read_id, qid, revision)).fetchone()
                if not row or _hash(json.loads(row[0])) != row[1]:
                    raise ValueError("revisit_basis_unverified")
            records.append({**decision, "recorded_at": stamp, "agenda_id": identity,
                            "result_hash": digest, "basis_hash": basis_hash})
        except (ValueError, TypeError):
            continue
    return records


def _basis(conn, key, question):
    reads = _read_rows(conn, key, question["question_id"], question["revision"])
    if not reads:
        return None
    payload = {"question_id": question["question_id"], "question_revision": question["revision"],
               "question": question["question"], "why_care": question["why_care"],
               "question_unknown": question["unknown"], "question_state": question["state"],
               "actual_reads": reads}
    return payload, _hash(payload)


def candidate(conn, key, question, *, now):
    import companion_learning_agenda as agenda
    if not QUESTION_REVISIT_RELEASED or question.get("state") not in {"open", "partial"}:
        return None
    qid, revision = question["question_id"], question["revision"]
    # Real sources and owner suggestions retain priority. A revisit cannot
    # invent another URL when the existing natural reading chain is exhausted.
    active = conn.execute("SELECT 1 FROM companion_learning_agenda WHERE scope_key=? AND question_id=? "
        "AND question_revision=? AND action_kind<>? AND status IN ('ready','retryable','claimed','running') LIMIT 1",
        (key, qid, revision, ACTION)).fetchone()
    if active:
        return None
    basis = _basis(conn, key, question)
    if basis is None:
        return None
    payload, digest = basis
    if agenda._now(now) < agenda._now(payload["actual_reads"][0]["recorded_at"]) + MIN_INTERVAL:
        return None
    if any(record["basis_hash"] == digest for record in _records(conn, key, qid, revision)):
        return None
    source_id = f"question-revisit:{qid}:{revision}:{digest}"
    identity = agenda._item_id(ACTION, source_id, digest, None, revision, question["question"], "", question_id=qid)
    return {"agenda_id": identity, "source_kind": ACTION, "action_kind": ACTION,
            "source_id": source_id, "source_hash": digest, "source_revision": revision,
            "question": question["question"], "url": "", "seed_source": "own-question:" + qid,
            "question_id": qid, "question_revision": revision}


def is_current(conn, key, question, item):
    if (not QUESTION_REVISIT_RELEASED or not isinstance(question, dict) or question.get("state") not in {"open", "partial"}
            or question.get("revision") != item.get("question_revision")
            or item.get("action_kind") != ACTION or item.get("url") not in {"", None}):
        return False
    basis = _basis(conn, key, question)
    return bool(basis and basis[1] == item.get("source_hash")
                and item.get("source_id") == f"question-revisit:{question['question_id']}:{question['revision']}:{basis[1]}")


def _resume_predecessor(conn, key, qid, revision):
    """A same-question resume receipt is the only cross-version read authority."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if own.HISTORY not in tables or type(revision) is not int or revision <= 1:
        return None
    rows = conn.execute(f"SELECT action_id,event_json,payload_hash FROM {own.HISTORY} "
        "WHERE scope_key=? AND question_id=? AND revision=? AND event_json LIKE ? "
        "ORDER BY created_at DESC LIMIT 4", (key, qid, revision, '%"kind":"reconsideration"%')).fetchall()
    for action_id, raw, digest in rows:
        try:
            event = json.loads(raw)
            if (not isinstance(event, dict) or _hash(event) != digest or event.get("kind") != "reconsideration"
                    or event.get("question_id") != qid or event.get("revision") != revision
                    or event.get("from_revision") != revision - 1 or event.get("choice") != "resume"):
                continue
            expected_action = hashlib.sha256(
                f"reconsideration\0{key}\0{event['agenda_id']}\0{event['result_hash']}".encode()).hexdigest()[:32]
            if action_id != expected_action:
                continue
            row = conn.execute("SELECT result_json,result_hash,started_at,last_trigger_id FROM companion_learning_agenda "
                "WHERE scope_key=? AND question_id=? AND question_revision=? AND agenda_id=? "
                "AND action_kind='question_clue_review' AND status='no_learning'",
                (key, qid, revision - 1, event["agenda_id"])).fetchone()
            if not row or not row[2] or not row[3] or row[1] != event["result_hash"]:
                continue
            result = json.loads(row[0])
            choice, hints = result.get("question_reconsideration"), result.get("question_clue_decisions")
            if (not isinstance(result, dict) or _hash(result) != row[1]
                    or result.get("question_id") != qid or result.get("question_revision") != revision - 1
                    or not isinstance(choice, dict) or choice.get("choice") != "resume"
                    or choice.get("brain_choice") != "continue_learning" or choice.get("reason") != event.get("reason")
                    or not isinstance(hints, list) or len(hints) != 1 or hints[0].get("outcome") != "adopted"
                    or hints[0].get("clue_id") != event.get("clue_id") or hints[0].get("clue_hash") != event.get("clue_hash")):
                continue
            return revision - 1
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    return None


def read_journey(root, scope, question_id, revision):
    key, encoded = own._scope(scope)
    database = own.catalog._database_path(Path(root).resolve(strict=True), create=False)
    conn = own.catalog._connect_readonly(database)
    try:
        own._registered(conn, key, encoded)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(companion_learning_agenda)")}
        if not {"question_id", "question_revision", "source_hash", "result_hash", "started_at", "last_trigger_id"}.issubset(columns):
            return {"revisits": [], "reads": []}
        reads = _read_rows(conn, key, question_id, revision, include_put_aside=True)
        previous, seen = revision, {revision}
        for _ in range(8):
            previous = _resume_predecessor(conn, key, question_id, previous)
            if previous is None or previous in seen:
                break
            seen.add(previous)
            reads.extend({**item, "inherited_from_revision": previous}
                         for item in _read_rows(conn, key, question_id, previous, include_put_aside=True))
        unique = {item["agenda_id"]: item for item in reads}
        reads = sorted(unique.values(), key=lambda item: (item["recorded_at"], item["agenda_id"]), reverse=True)[:6]
        return {"revisits": _records(conn, key, question_id, revision), "reads": reads}
    finally:
        conn.close()


def list_revisits(root, scope, question_id, revision):
    return read_journey(root, scope, question_id, revision)["revisits"]


def execute(root, scope, item, *, decider, lease_guard):
    import companion_daily_learning as daily
    from companion_brain import build_brain_context
    qid, revision = item.get("question_id"), item.get("question_revision")
    identity = {"question_id": qid, "question_revision": revision}
    key, encoded = own._scope(scope)
    conn = own.catalog._connect_readonly(own.catalog._database_path(Path(root), create=False))
    try:
        own._registered(conn, key, encoded)
        question = next((value for value in own.list_questions(root, scope, limit=100)["items"]
                        if value["question_id"] == qid), None)
        if not lease_guard() or not is_current(conn, key, question, item):
            return {"status": "superseded", "reason": "revisit_basis_changed", **identity}
        payload, digest = _basis(conn, key, question)
    finally:
        conn.close()
    scene = {"channel": scope["kind"], "session_id": scope["sessionId"],
             "conversation_id": scope["conversationId"], "brain_mode": "learning"}
    context = build_brain_context(scene, sources=[{
        "source_id": "own-question:" + qid, "kind": "own_interest", "owner": "nai",
        "attribution": "verified_existing_question", "text": question["why_care"], "temporal": "current",
        "scope": {key: scene[key] for key in ("channel", "session_id", "conversation_id")}}],
        contract={"choices": ["continue_learning", "stop_learning"], "constraints": {
            "mandatory_receipt": False, "explicit_request": False, "urgent": False, "direct_question": False}})
    prompt = {**payload, "action_kind": ACTION, "content": "", "links": [], "brain_context": context}
    try:
        reflection = decider(prompt)
    except Exception as error:
        return {"status": "failed", "reason": "model_execution_failed",
                "model_failure": daily._safe_model_failure(error), **identity}
    if not lease_guard():
        return {"status": "superseded", "reason": "agenda_lease_lost", **identity}
    decision = (daily._learning_brain_decision(reflection, prompt["brain_context"], question["question"],
                                             allow_legacy=False) if isinstance(reflection, dict) else None)
    if decision is None:
        return {"status": "failed", "reason": "brain_decision_invalid", **identity}
    try:
        revisit = validate_revisit(reflection.get("question_revisit"))
        if revisit["read_agenda_ids"] != [value["agenda_id"] for value in payload["actual_reads"]]:
            raise ValueError("revisit_basis_unverified")
    except ValueError:
        return {"status": "failed", "reason": "question_revisit_invalid", **identity}
    return {"status": "no_learning", "reason": "question_revisited", **identity,
            "question_revisit": revisit}
