"""Read-only adapter for owner questions from one already bound scope."""
from pathlib import Path
from datetime import datetime
import re
import sqlite3
import sys
from urllib.parse import urlsplit


_STATES = {"open", "partial", "answered", "put_aside"}
_SOURCE_ORIGINS = {"internal_decision", "accepted_reply", "agenda_follow_up"}
_QUESTION_OUTCOMES = {"accepted", "silent", "learned", "no_learning"}


def _text(value, limit=600):
    return value[:limit] if isinstance(value, str) else ""


def _optional_text(value, limit=80):
    text = _text(value, limit)
    return text or None


def _instant(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.tzinfo is not None
    except (ValueError, OverflowError):
        return False


def _source_rows(value):
    if not isinstance(value, list):
        return [], True
    result = []
    invalid = len(value) > 20
    for row in value[:20]:
        if not isinstance(row, dict):
            invalid = True
            continue
        kind = row.get("kind", row.get("type"))
        role = row.get("evidence_role")
        if kind == "daily_attempt":
            day = row.get("day")
            attempt_no = row.get("attempt_no")
            result_hash = row.get("result_hash")
            expected_fields = {"kind", "event_id", "day", "attempt_no", "result_hash", "source_hash",
                               "url", "occurred_at", "source_type", "outcome", "evidence_role",
                               "evidence_origin", "proof_ref"}
            url = row.get("url")
            try:
                parsed_url = urlsplit(url) if isinstance(url, str) else None
                safe_url = bool(parsed_url and parsed_url.scheme == "https" and parsed_url.hostname
                                and not parsed_url.username and not parsed_url.password)
            except ValueError:
                safe_url = False
            expected_origin = "internal_decision" if role == "interest_basis" else "daily_follow_up"
            if (set(row) != expected_fields
                    or not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day)
                    or not _valid_day(day) or type(attempt_no) is not int or attempt_no < 1
                    or not isinstance(result_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", result_hash)
                    or not isinstance(row.get("source_hash"), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", row.get("source_hash", ""))
                    or not _instant(row.get("occurred_at")) or row.get("source_type") != "public_read"
                    or row.get("event_id") != f"daily-attempt:{day}:{attempt_no}"
                    or not isinstance(row.get("outcome"), str)
                    or row.get("outcome") not in {"learned", "no_learning"}
                    or not isinstance(role, str) or role not in {"interest_basis", "question_basis"}
                    or row.get("evidence_origin") != expected_origin
                    or row.get("proof_ref") != f"daily-attempt:{day}:{attempt_no}:{result_hash}"
                    or not safe_url):
                invalid = True
                continue
            result.append({"kind": kind, "event_id": row["event_id"], "day": day,
                           "attempt_no": attempt_no, "result_hash": result_hash,
                           "source_hash": row["source_hash"], "url": url[:2000],
                           "occurred_at": row["occurred_at"][:80], "source_type": row["source_type"],
                           "outcome": row["outcome"], "evidence_role": role,
                           "evidence_origin": row["evidence_origin"], "proof_ref": row["proof_ref"]})
            continue
        origin = row.get("evidence_origin")
        proof_ref = row.get("proof_ref")
        outcome = row.get("outcome")
        agenda_result = kind == "agenda_result"
        agenda_id = row.get("agenda_id")
        result_hash = row.get("result_hash")
        if (not all(isinstance(row.get(key), str) and row[key] for key in ("event_id", "source_hash"))
                or not _instant(row.get("occurred_at")) or not isinstance(kind, str) or not kind
                or not isinstance(role, str) or role not in {"interest_basis", "question_basis"}
                or (origin is not None and (not isinstance(origin, str) or origin not in _SOURCE_ORIGINS))
                or (proof_ref is not None and (not isinstance(proof_ref, str) or not proof_ref or len(proof_ref) > 160))
                or (origin == "internal_decision" and not isinstance(proof_ref, str))
                or (origin == "agenda_follow_up" and not agenda_result)
                or (agenda_result and (
                    row.get("source_type") != "public_read"
                    or not isinstance(agenda_id, str) or not re.fullmatch(r"[a-f0-9]{32}", agenda_id)
                    or row.get("event_id") != "agenda:" + agenda_id
                    or not isinstance(result_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", result_hash)
                    or not isinstance(row.get("source_hash"), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", row.get("source_hash", ""))
                    or not isinstance(row.get("url"), str) or not row["url"].startswith("https://")
                    or proof_ref != f"agenda-result:{agenda_id}:{result_hash}"
                    or (role == "interest_basis" and origin != "internal_decision")
                    or (role == "question_basis" and origin != "agenda_follow_up")
                    or not isinstance(outcome, str) or outcome not in {"learned", "no_learning"}))
                or (not agenda_result and outcome is not None
                    and (not isinstance(outcome, str) or outcome not in {"accepted", "silent"}))
                or (outcome is not None and (not isinstance(outcome, str) or outcome not in _QUESTION_OUTCOMES))):
            invalid = True
            continue
        source = {"event_id": row["event_id"][:160], "source_hash": row["source_hash"][:256],
                  "occurred_at": row["occurred_at"][:80], "kind": kind[:80], "evidence_role": role}
        if isinstance(row.get("source_type"), str):
            source["source_type"] = row["source_type"][:80]
        if kind == "agenda_result":
            source["agenda_id"] = row["agenda_id"][:160]
            source["result_hash"] = row["result_hash"]
            source["url"] = row["url"][:2000]
        if isinstance(origin, str):
            source["evidence_origin"] = origin
        if isinstance(proof_ref, str):
            source["proof_ref"] = proof_ref
        if isinstance(outcome, str):
            source["outcome"] = outcome
        result.append(source)
    return result, invalid or not result


def _valid_day(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d") == value
    except (TypeError, ValueError, OverflowError):
        return False


def _material_rows(value):
    if not isinstance(value, list):
        return [], True
    result = []
    invalid = len(value) > 20
    for row in value[:20]:
        if not isinstance(row, dict):
            invalid = True
            continue
        read_at = row.get("read_at", row.get("occurred_at"))
        if not all(isinstance(row.get(key), str) and row[key] for key in ("url", "sha256")) or not _instant(read_at):
            invalid = True
            continue
        if len(row["url"]) > 4096:
            invalid = True
            continue
        material = {key: row[key][:160] for key in ("sha256", "agenda_id", "daily_attempt_id")
                    if isinstance(row.get(key), str)}
        material["url"] = row["url"]
        daily_attempt_id = row.get("daily_attempt_id")
        if daily_attempt_id is not None and (not isinstance(daily_attempt_id, str)
                or not re.fullmatch(r"\d{4}-\d{2}-\d{2}:[1-9]\d*", daily_attempt_id)):
            invalid = True
            continue
        material["occurred_at"] = read_at[:80]
        if material:
            result.append(material)
    return result, invalid


def _finding_rows(value):
    if not isinstance(value, list):
        return [], True
    result = []
    invalid = len(value) > 20
    for row in value[:20]:
        if isinstance(row, str):
            result.append({"text": _text(row)})
        elif isinstance(row, dict):
            text = row.get("finding", row.get("text"))
            unresolved = row.get("unknown", row.get("unresolved"))
            finding = {"text": _text(text)} if isinstance(text, str) else {}
            if isinstance(row.get("basis"), str):
                finding["basis"] = _text(row["basis"])
            if isinstance(unresolved, str):
                finding["unresolved"] = _text(unresolved)
            for key in ("agenda_id", "result_status", "source_hash"):
                if isinstance(row.get(key), str):
                    finding[key] = row[key][:160]
            if finding:
                result.append(finding)
            else:
                invalid = True
        else:
            invalid = True
    return result, invalid


def _project(item):
    if not isinstance(item, dict):
        return None
    question_id = item.get("question_id")
    revision = item.get("revision")
    if (not isinstance(question_id, str) or not question_id or type(revision) is not int or revision < 1
            or not isinstance(item.get("question"), str) or not item["question"].strip()
            or not isinstance(item.get("why_care"), str) or not item["why_care"].strip()
            or not isinstance(item.get("unknown"), str)
            or not _instant(item.get("first_occurred_at")) or not _instant(item.get("registered_at"))):
        return None
    state = item.get("state")
    if not isinstance(state, str) or state not in _STATES:
        return None
    sources, bad_sources = _source_rows(item.get("sources"))
    materials, bad_materials = _material_rows(item.get("materials"))
    findings, bad_findings = _finding_rows(item.get("findings"))
    return {
        "question_id": question_id[:160], "revision": revision,
        "question": _text(item.get("question"), 500),
        "why_care": _text(item.get("why_care"), 800),
        "unknown": _text(item.get("unknown"), 800),
        "state": state,
        "first_occurred_at": _optional_text(item.get("first_occurred_at")),
        "registered_at": _optional_text(item.get("registered_at")),
        "last_progress_at": _optional_text(item.get("last_progress_at")),
        "updated_at": _optional_text(item.get("updated_at")),
        "sources": sources,
        "materials": materials,
        "findings": findings,
        "_projection_partial": bad_sources or bad_materials or bad_findings,
        "agenda_ids": [value[:160] for value in item.get("agenda_ids", [])[:20]
                       if isinstance(value, str)] if isinstance(item.get("agenda_ids"), list) else [],
    }


def list_bound_questions(project, root, scope, *, limit=30):
    """Read question records for a caller-validated existing route/scope only.

    Missing or malformed store data stays unavailable; callers must not turn it
    into an empty list. The store remains responsible for exact scope and source
    verification.
    """
    runtime = str(Path(project) / "tools" / "companion-runtime")
    if runtime not in sys.path:
        sys.path.insert(0, runtime)
    try:
        from companion_own_questions import list_questions
    except (ImportError, OSError):
        return {"status": "unavailable", "items": [], "error": "question_store_unavailable"}
    try:
        value = list_questions(root, scope, limit=limit)
    except Exception as exc:
        return {"status": "unavailable", "items": [], "error": "question_read_failed",
                "error_type": type(exc).__name__}
    if not isinstance(value, dict) or value.get("status") not in {"ok", "empty", "partial"} or not isinstance(value.get("items"), list):
        return {"status": "unavailable", "items": [], "error": "question_response_invalid"}
    items = []
    invalid = 0
    partial = value.get("status") == "partial"
    for raw in value["items"][:max(0, min(int(limit), 100))]:
        item = _project(raw)
        if item is not None:
            partial = partial or item.pop("_projection_partial")
            if item["materials"]:
                try:
                    from companion_question_revisit import read_journey
                    journey = read_journey(root, scope, item["question_id"], item["revision"])
                    history = journey["revisits"]
                    by_read = {(r["agenda_id"], r["source_sha256"]): r for r in journey["reads"]}
                    for material in item["materials"]:
                        read = by_read.get((material.get("agenda_id"), material["sha256"]))
                        if read and read["source"] == material["url"] and read.get("remaining_unknown"):
                            material["remaining_unknown"] = _text(read["remaining_unknown"], 600)
                    item["revisits"] = [
                        {"outcome": row["outcome"], "recorded_at": row["recorded_at"],
                         **{key: _text(row.get(key), 600) for key in ("reason", "next_angle", "waiting_for")}}
                        for row in history if isinstance(row, dict) and _instant(row.get("recorded_at"))
                        and row.get("outcome") in ("wait_for_evidence", "put_aside", "fade")
                    ]
                except (ImportError, OSError, ValueError, RuntimeError, sqlite3.Error):
                    item["revisit_status"] = "unavailable"
            items.append(item)
        else:
            invalid += 1
    if value["items"] and not items:
        return {"status": "unavailable", "items": [], "error": "question_items_unverifiable"}
    status = "partial" if partial or invalid else "ok" if items else "empty"
    return {"status": status, "items": items,
            **({"error": "some_question_items_unverifiable"} if invalid else {})}
