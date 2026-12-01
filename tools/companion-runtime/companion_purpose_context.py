"""Bounded, read-only purpose continuity from original same-scope records.

Attention/disposition is separate from engineering execution. This projection
does not create work, reopen questions, or make an owner suggestion evidence.
"""
from __future__ import annotations

import json
from pathlib import Path

import companion_own_questions as own


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _execution(conn, key, qid, revision):
    needed = {"scope_key", "question_id", "question_revision", "agenda_id", "status", "action_kind",
              "updated_at", "result_json", "result_hash"}
    columns = {row[1] for row in conn.execute("PRAGMA table_info(companion_learning_agenda)")}
    if not needed.issubset(columns):
        return None
    rows = conn.execute("SELECT agenda_id,status,action_kind,updated_at,result_json,result_hash "
        "FROM companion_learning_agenda WHERE scope_key=? AND question_id=? AND question_revision=? "
        "ORDER BY updated_at DESC,agenda_id LIMIT 12", (key, qid, revision)).fetchall()
    # Internal suggestion/revisit decisions cannot erase the last reader's
    # engineering failure. Their subjective outcome is projected separately.
    selected = next((row for row in rows if row[2] in {"public_read", "link_discovery"}), rows[0] if rows else None)
    if selected is None:
        return None
    agenda_id, state, action, stamp, raw, digest = selected
    value = {"status": state, "action": action, "agenda_id": agenda_id, "at": stamp}
    if raw:
        from companion_learning_agenda import _decode_result
        result = _decode_result(raw, digest)
        if not isinstance(result, dict) or result.get("question_id") != qid or result.get("question_revision") != revision:
            return {"status": "unverified", "agenda_id": agenda_id}
        reason = result.get("reason")
        if isinstance(reason, str):
            value["reason"] = reason
        failure = result.get("model_failure")
        if result.get("status") == "failed" and isinstance(failure, dict) and isinstance(failure.get("category"), str):
            value["failure_category"] = failure["category"]
    return value


def _item(question, journey, pending, execution, current_basis_hash=None):
    item = {"question_id": question["question_id"], "revision": question["revision"],
            "question": question["question"], "why_care": question["why_care"], "state": question["state"],
            "unknown": question.get("unknown", "")}
    reads = journey.get("reads", [])
    if reads:
        read = reads[0]
        item["latest_progress"] = {"kind": "partial" if read.get("finding") else "read_without_answer",
            "agenda_id": read["agenda_id"], "at": read["recorded_at"],
            "summary": read.get("finding") or read.get("remaining_unknown") or "已读材料，尚无本题结论。"}
    else:
        item["latest_progress"] = {"kind": "none"}
    revisits = journey.get("revisits", [])
    if question["state"] == "put_aside":
        explicit = next((row for row in reversed(question.get("findings", []))
                         if isinstance(row, dict) and row.get("action") == "put_aside"), None)
        item["disposition"] = {"kind": "put_aside",
            "reason": explicit.get("finding", "") if explicit else "原题明确记为暂放，原因未提供。"}
    elif question["state"] == "answered":
        item["disposition"] = {"kind": "answered"}
    elif revisits:
        latest = revisits[0]
        item["disposition"] = {"kind": latest["outcome"], "reason": latest["reason"],
            "next_angle": latest["next_angle"], "waiting_for": latest["waiting_for"],
            "agenda_id": latest["agenda_id"], "at": latest["recorded_at"],
            "basis_current": latest.get("basis_hash") == current_basis_hash}
    else:
        # No URL/no ready agenda item is not an interest disposition.
        item["disposition"] = {"kind": "unresolved"}
    if execution is not None:
        if execution.get("agenda_id") == item.get("latest_progress", {}).get("agenda_id"):
            execution = {key: value for key, value in execution.items() if key not in {"agenda_id", "at"}}
        item["execution"] = execution
    if pending:
        item["pending_clues"] = [{"clue_id": row["clue_id"], "text": row["text"]} for row in pending[:2]]
        item["pending_clue_count"] = len(pending)
    return item


def _bounded(item, text_limit):
    """Short excerpts are marked; IDs/revisions/statuses remain exact."""
    text_fields = {"question", "why_care", "unknown", "reason", "next_angle", "waiting_for", "summary", "text"}
    changed = False
    def visit(value):
        nonlocal changed
        if isinstance(value, list):
            return [visit(row) for row in value]
        if not isinstance(value, dict):
            return value
        result = {}
        for key, content in value.items():
            if key in text_fields and isinstance(content, str) and len(content) > text_limit:
                result[key] = content[:text_limit - 1] + "…"
                changed = True
            else:
                result[key] = visit(content)
        return result
    result = visit(item)
    if changed:
        result["truncated"] = True
    return result


def read_purpose_context(root, scope, limit=3, max_chars=1000):
    """Return <=3 complete summaries; the entire compact JSON fits max_chars."""
    if type(limit) is not int or not 1 <= limit <= 3:
        raise ValueError("purpose_limit_invalid")
    if type(max_chars) is not int or not 64 <= max_chars <= 1000:
        raise ValueError("purpose_budget_invalid")
    result = {"status": "empty", "items": [], "omitted": 0}
    conn = None
    try:
        import companion_question_revisit as revisit
        import companion_question_clues as clues
        root = Path(root).resolve(strict=True)
        key, encoded = own._scope(scope)
        conn = own.catalog._connect_readonly(own.catalog._database_path(root, create=False))
        own._registered(conn, key, encoded)
        questions = own.list_questions(root, scope, limit=100).get("items", [])
        result["omitted"] = len(questions)
        for question in questions:
            if len(result["items"]) >= limit:
                break
            qid, revision = question["question_id"], question["revision"]
            journey = revisit.read_journey(root, scope, qid, revision)
            pending = clues.pending_clues(root, scope, qid, revision)
            basis = revisit._basis(conn, key, question) if journey.get("reads") else None
            item = _item(question, journey, pending, _execution(conn, key, qid, revision), basis[1] if basis else None)
            for cap in (96, 48, 24):
                trial = {"status": "ok", "items": [*result["items"], _bounded(item, cap)],
                         "omitted": result["omitted"] - 1}
                if _size(trial) <= max_chars:
                    result = trial
                    break
        if not result["items"] and questions:
            result["status"] = "omitted_by_budget"
        return result
    except Exception:
        # Optional state projection must not fabricate "no interest" when a
        # catalog/scope/provenance check fails, nor reveal paths/private errors.
        return {"status": "unavailable", "items": [], "omitted": 0}
    finally:
        if conn is not None:
            conn.close()
