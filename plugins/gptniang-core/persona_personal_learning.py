"""Read-only personal learning projection across already bound growth routes.

This layer treats routes as provenance and correction context. It does not create
bindings, write learning data, or expose cross-route correction authority.
"""
from datetime import datetime, timedelta, timezone, date
from pathlib import Path
import sys
import json
import hashlib
import re
from urllib.parse import urlsplit

import persona_learning_home as scoped_home

SHANGHAI = timezone(timedelta(hours=8))
DAY_COUNT = 7


def _days(day=None, now=None):
    now = now or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("clock_invalid")
    today = now.astimezone(SHANGHAI).date()
    days = [(today - timedelta(days=i)).isoformat() for i in range(DAY_COUNT)]
    selected = day or days[0]
    if not isinstance(selected, str) or selected not in days:
        raise ValueError("day_outside_recent_week")
    return selected, days


def _parse_time(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _within(value, start, end):
    parsed = _parse_time(value)
    return parsed is not None and start <= parsed < end


def _verified_origin(project, root, scope, item):
    """Classify an origin only after candidate/event/hash/scope linkage checks."""
    try:
        import companion_memory_catalog as catalog
        import companion_growth_store as growth
        from contextlib import closing
        key, _ = growth.normalize_scope(scope)
        database = catalog._database_path(Path(root), create=False)
        if not database.is_file() or database.is_symlink():
            return None
        candidate_id = item.get("candidate_id")
        with closing(catalog._connect_readonly(database)) as conn:
            row = conn.execute("""SELECT source_event_id,source_hash,metadata_json,revision FROM growth_candidates
                WHERE scope_key=? AND candidate_id=?""", (key, candidate_id)).fetchone()
            if not row:
                return None
            event_id, source_hash, metadata_json, revision = row
            metadata = json.loads(metadata_json)
            item_meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            if (not isinstance(metadata, dict) or item.get("revision") != revision
                    or metadata != item_meta or metadata.get("source_event_id") != event_id
                    or metadata.get("source_hash") != source_hash
                    or item_meta.get("source_event_id") != event_id
                    or item_meta.get("source_hash") != source_hash
                    or not isinstance(source_hash, str) or not source_hash or len(source_hash) > 256):
                return None
            from persona_growth import _basis
            candidate = growth.get_candidate(conn, scope, candidate_id, read_only=True)
            if (not candidate or candidate.get("revision") != revision or candidate.get("metadata") != metadata):
                return None
            basis = _basis(conn, key, candidate)
            if (not basis.get("sources") or basis["sources"][0].get("status") != "available"
                    or basis["sources"][0].get("id") != event_id):
                return None
            event_row = conn.execute("""SELECT event_json,state,source_hash FROM experience_events
                WHERE scope_key=? AND event_id=? AND source_hash=?""", (key, event_id, source_hash)).fetchone()
            if not event_row or event_row[2] != source_hash:
                return None
            event = json.loads(event_row[0])
            trusted_event = growth._validate_source(conn, key, event_id, source_hash)
            if trusted_event != event:
                return None
            facts = event.get("facts") if isinstance(event, dict) else None
            if (not isinstance(facts, str) or event.get("event_id") != event_id or event.get("source_hash") != source_hash
                    or metadata.get("source_event_kind") != event.get("event_kind")):
                return None
            plugin = metadata.get("source_plugin")
            kind = event.get("event_kind")
            if (plugin in {"companion-daily-learning@1.0.0", "companion-wake-agenda@1.0.0"}
                    and kind == "exploration" and event.get("actor_id") == "nai"
                    and event.get("outcome") == "learned" and event_row[1] == "settled"
                    and hashlib.sha256(facts.encode("utf-8")).hexdigest() == source_hash):
                return {"type": "self_reading", "label": "奈自主阅读/探索"}
            if kind in {"chat", "conversation", "explicit_correction", "commitment"}:
                return {"type": "qq_chat", "label": "QQ聊天来源"}
            if kind == "tool_result":
                return {"type": "tool_task", "label": "工具任务来源"}
    except Exception:
        return None
    return None


def _valid_novelty(novelty, source_sha256):
    if (not isinstance(novelty, dict) or set(novelty) !=
            {"kind", "compared_prior_ids", "delta", "supporting_quote"}
            or novelty.get("kind") not in {"new", "review"}
            or not isinstance(novelty.get("compared_prior_ids"), list)
            or any(not isinstance(value, str) or not value for value in novelty["compared_prior_ids"])
            or len(set(novelty["compared_prior_ids"]) ) != len(novelty["compared_prior_ids"])
            or not isinstance(novelty.get("delta"), str)
            or not isinstance(novelty.get("supporting_quote"), str)
            or not isinstance(source_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", source_sha256)):
        return False
    if novelty["kind"] == "new":
        return bool(novelty["delta"].strip() and novelty["supporting_quote"].strip())
    return bool(novelty["compared_prior_ids"])


def _confirmation(item, daily=None, agenda=None, *, origin_verified=False):
    if not origin_verified:
        return {"status": "saved_unverified", "reason": "来源链尚未通过同scope核验，不计算新增性"}
    novelty = None
    source_sha256 = None
    meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    cid, revision = item.get("candidate_id"), item.get("revision")
    if isinstance(daily, dict) and daily.get("candidate_id") == cid and daily.get("revision") == revision:
        daily_decision = daily.get("decision")
        if (daily.get("event_id") == meta.get("source_event_id")
                and daily.get("event_hash") == meta.get("source_hash")
                and isinstance(daily_decision, dict)):
            novelty = daily_decision.get("novelty")
            source_sha256 = daily.get("source_sha256")
    if novelty is None and item.get("source_type") == "wake_learning" and isinstance(agenda, list):
        for raw in agenda:
            last = raw.get("last_result") if isinstance(raw, dict) else None
            if (isinstance(last, dict) and last.get("candidate_id") == cid and last.get("revision") == revision
                    and raw.get("status") in {"learned", "retired"}
                    and last.get("event_id") == meta.get("source_event_id")
                    and last.get("event_hash") == meta.get("source_hash")):
                novelty = last.get("novelty")
                source_sha256 = last.get("source_sha256")
                break
    if _valid_novelty(novelty, source_sha256) and novelty.get("kind") == "review":
        return {"status": "review", "reason": "同scope、同候选版本的原执行记录明确标为复习，不计作新增知识"}
    if _valid_novelty(novelty, source_sha256) and novelty.get("kind") == "new":
        return {"status": "confirmed_new", "reason": "同scope、同候选版本的原执行记录包含完整新颖性依据及材料哈希"}
    # The current scoped reader verifies candidate/source/scope linkage, but
    # legacy learned rows may predate novelty evidence. Do not upgrade them.
    return {"status": "saved_unverified", "reason": "已保存的候选缺少可核的新颖性凭据"}


def _raw_agenda_for_bound_scope(root, scope):
    """Read novelty metadata from the already-bound scope; never project raw text."""
    try:
        from companion_learning_agenda import read_agenda
        value = read_agenda(root, scope, limit=100)
        if isinstance(value, dict) and value.get("status") in {"ok", "empty"} and isinstance(value.get("items"), list):
            return value["items"]
    except Exception:
        pass
    return []


def _later_use_status(item):
    uses = item.get("later_use") if isinstance(item.get("later_use"), list) else []
    revision = item.get("revision")
    for use in uses:
        if (isinstance(use, dict) and use.get("stage") == "accepted_reply"
                and use.get("outcome") == "applied" and use.get("receipt_id")
                and use.get("revision") == revision):
            return {"status": "applied_with_receipt", "revision": revision,
                    "receipt_id": use.get("receipt_id")}
    if uses and not all(isinstance(use, dict) and use.get("status") == "opportunity_not_seen" for use in uses):
        return {"status": "not_confirmed", "reason": "仅有检索或不完整使用记录，尚无同版本已接受应用回执"}
    return {"status": "not_observed", "reason": "未观察到同版本的已接受应用回执"}


def _selected_day(value, selected):
    parsed = _parse_time(value)
    return parsed is not None and parsed.astimezone(SHANGHAI).date().isoformat() == selected


def _paged_owner_reader(reader, authorize_owner):
    rows = []
    cursor = None
    seen = set()
    status = "empty"
    errors = []
    # The existing readers cap page size. Stop on empty, exhausted, repeated
    # cursor, or a conservative upper bound; no arbitrary roots are accepted.
    exhausted = True
    for _ in range(100):
        page = reader(authorize_owner=authorize_owner, cursor=cursor, page_size=20)
        if not isinstance(page, dict):
            return rows, "unavailable", ["invalid_reader_response"]
        status = page.get("status", "unavailable")
        errors.extend(page.get("errors", []) if isinstance(page.get("errors"), list) else [])
        if status in {"denied", "invalid", "unavailable"}:
            return rows, status, errors
        current = page.get("items") if isinstance(page.get("items"), list) else []
        rows.extend(current)
        cursor = page.get("next_cursor")
        if not cursor:
            break
        if cursor in seen:
            errors.append("pagination_truncated")
            break
        seen.add(cursor)
    else:
        exhausted = False
    if not exhausted:
        errors.append("pagination_truncated")
    return rows, status, errors


def _owner_desktop_rows(authorize_owner, selected):
    from persona_daily_experiences import list_owner_daily_experiences
    rows, status, errors = _paged_owner_reader(list_owner_daily_experiences, authorize_owner)
    return [row for row in rows if isinstance(row, dict) and row.get("scope") == "owner_desktop"
            and _selected_day(row.get("occurred_at"), selected)], status, errors


def _owner_exploration_rows(authorize_owner, selected):
    from persona_experiences import list_owner_experiences
    rows, status, errors = _paged_owner_reader(list_owner_experiences, authorize_owner)
    return [row for row in rows if isinstance(row, dict) and row.get("verification") == "verified"
            and _selected_day(row.get("occurred_at"), selected)], status, errors


def _own_questions(route_rows):
    """Read only questions already registered in existing bound scopes."""
    from persona_own_questions import list_bound_questions

    questions = []
    unavailable = []
    seen = set()
    bound = len(route_rows)
    read = 0
    for route, label, root, scope in route_rows:
        response = list_bound_questions(Path(__file__).resolve().parents[2], root, scope, limit=30)
        status = response.get("status") if isinstance(response, dict) else None
        if status not in {"ok", "empty", "partial"}:
            unavailable.append({"route": route, "label": label,
                                "reason": str(response.get("error", "question_source_unavailable"))[:80]
                                if isinstance(response, dict) else "question_response_invalid"})
            continue
        read += 1
        if status == "partial":
            unavailable.append({"route": route, "label": label,
                                "reason": str(response.get("error", "some_question_items_unverifiable"))[:80]})
        for item in response.get("items", []):
            identity = (route, item.get("question_id"))
            if identity in seen:
                continue
            seen.add(identity)
            row = dict(item)
            row.update(route=route, route_label=label, route_kind=scope.get("kind"))
            questions.append(row)
    questions.sort(key=lambda item: (item.get("updated_at", ""), item.get("first_occurred_at", ""),
                                     item.get("route", ""), item.get("question_id", "")), reverse=True)
    if unavailable or bound == 0:
        status = "partial" if read else "unavailable"
    else:
        status = "ok" if questions else "empty"
    return questions, {"status": status, "bound": bound, "read": read,
                       "unavailable": unavailable}


def _question_action_origin(action, route, question_index):
    """Label question-linked work only when route, id, and revision match exactly."""
    source_kind = action.get("source_kind")
    question_id = action.get("question_id")
    revision = action.get("question_revision")
    known_question_work = source_kind in {
        "own_question_search", "own_question_material", "own_question_lead",
        "agenda_follow_up", "agenda_follow_up_discovery",
        "agenda_entity_follow_up", "agenda_entity_review", "daily_entity_follow_up",
    }
    if not known_question_work or type(revision) is not int:
        return None, []
    question = question_index.get((route, question_id, revision)) if isinstance(question_id, str) else None
    if question is None:
        return None, []
    origin = {"type": "own_question", "label": "奈留下的问题"}
    seen = set()
    source_origins = []
    for source in question.get("sources", []):
        if not isinstance(source, dict):
            continue
        kind, source_type = source.get("kind"), source.get("source_type")
        identity = (kind, source_type)
        if identity in seen:
            continue
        seen.add(identity)
        projected = {}
        if isinstance(kind, str):
            projected["kind"] = kind
        if isinstance(source_type, str):
            projected["source_type"] = source_type
        if projected:
            source_origins.append(projected)
    return origin, source_origins


def _record_independent_coverage(result, source, status, errors):
    partial = status not in {"ok", "empty"}
    for error in errors:
        if error == "pagination_truncated":
            result["coverage"]["truncated"].append({"source": source})
            partial = True
        elif error == "some records are unverifiable":
            result["coverage"]["unverifiable"].append({"source": source, "count": "some"})
            partial = True
        elif error == "some experience roots are unavailable":
            result["coverage"]["unavailable"].append({"source": source, "reason": "some_roots_unavailable"})
            partial = True
        else:
            result["coverage"]["unavailable"].append({"source": source, "reason": "reader_issue"})
            partial = True
    if status not in {"ok", "empty"}:
        result["coverage"]["unavailable"].append({"source": source, "reason": "reader_" + str(status)[:40]})
    return partial


def _route_tuple(key, value):
    if not isinstance(key, str) or not key or not isinstance(value, (tuple, list)) or len(value) != 3:
        return None
    label, root, scope = value
    if not isinstance(label, str) or not label or root is None or not isinstance(scope, dict):
        return None
    try:
        # Reuse the same scope validator as the underlying read API. This does
        # not bind a route; it rejects malformed caller-supplied scope objects.
        import companion_growth_store as growth
        growth.normalize_scope(scope)
    except Exception:
        return None
    return label, root, scope


def _action_kind(item):
    novelty = item.get("novelty")
    if isinstance(novelty, dict) and novelty.get("kind") == "review":
        return "review"
    action = item.get("action_kind")
    if action in {"link_discovery", "source_discovery", "daily_link_discovery"}:
        return "discovery"
    if action in {"review", "read_review", "daily_review"}:
        return "review"
    if action in {"read", "public_read", "agenda_learning", "daily_learning"}:
        return "reading"
    last = item.get("last_result")
    if isinstance(last, dict) and last.get("status") == "learned":
        return "reading"
    if isinstance(last, dict) and last.get("status") == "no_learning" and last.get("source_sha256"):
        return "reading"
    if item.get("source_kind") in {"daily_follow_up", "daily_link"} and item.get("url"):
        return "discovery"
    return "local_work"


def _retryable_read_failure(action):
    """Treat a verified body read followed by model failure as an actual attempt, not an unstarted plan."""
    if (not isinstance(action, dict)
            or action.get("source_kind") not in {"own_question_lead", "own_question_material",
                "agenda_follow_up", "agenda_entity_review"}
            or action.get("action_kind") != "public_read"
            or action.get("status") != "retryable"
            or action.get("lifecycle") == "lease_expired"
            or type(action.get("attempt_count")) is not int or action["attempt_count"] < 1
            or not _parse_time(action.get("started_at"))
            or not isinstance(action.get("question_id"), str) or not action["question_id"]
            or type(action.get("question_revision")) is not int or action["question_revision"] < 1):
        return False
    result = action.get("last_result")
    if (not isinstance(result, dict) or result.get("status") != "failed"
            or result.get("reason") != "model_execution_failed"
            or result.get("source") != action.get("url")
            or result.get("question_id") != action.get("question_id")
            or result.get("question_revision") != action.get("question_revision")
            or not isinstance(result.get("source_sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", result["source_sha256"])):
        return False
    try:
        url = urlsplit(action.get("url", ""))
        return url.scheme == "https" and bool(url.hostname) and not url.username and not url.password
    except ValueError:
        return False


def personal_learning_home(project, routes, *, day=None, now=None, authorize_owner=None):
    """Aggregate one selected Shanghai day from explicitly bound sources.

    Args:
        project: gptniang-core project root consumed by the existing scoped API.
        routes: validated route map: key -> (human label, runtime root, scope).
        day: optional selected Shanghai day, constrained to the recent seven days.
        now: injectable aware clock for deterministic projection and tests.

    Returns `(http_status, payload)`. Each item/action keeps its exact route and
    original IDs; the endpoint remains read-only.
    """
    selected, days = _days(day, now)
    runtime_path = str(Path(project) / "tools/companion-runtime")
    if runtime_path not in sys.path:
        sys.path.insert(0, runtime_path)
    route_rows = []
    invalid_routes = []
    for key, value in (routes.items() if isinstance(routes, dict) else []):
        validated = _route_tuple(key, value)
        if validated:
            route_rows.append((key, *validated))
        else:
            invalid_routes.append(str(key)[:80])
    result = {
        "subject": "nai", "day": selected, "days": days,
        "status": "empty", "items": [], "actions": [],
        "questions": [], "question_coverage": {"status": "unavailable", "bound": 0, "read": 0,
                                                   "unavailable": []},
        "tools": {"qq": {"private_chats": [], "groups": []}},
        "coverage": {"bound": len(route_rows), "read": 0, "unavailable": [], "unverifiable": [], "truncated": [],
                     "invalid_routes": invalid_routes, "capabilities": {"personal_agenda": {}}},
    }
    result["coverage"]["independent_sources"] = {"owner_desktop": "unavailable", "exploration": "unavailable"}
    any_partial = False
    if not callable(authorize_owner):
        return 403, {"status": "denied", "error": "owner_authorization_required"}
    try:
        if authorize_owner() is not True:
            return 403, {"status": "denied", "error": "owner_authorization_denied"}
    except Exception:
        return 403, {"status": "denied", "error": "owner_authorization_unavailable"}
    if invalid_routes:
        any_partial = True
    if routes and not route_rows:
        any_partial = True
        result["coverage"]["unavailable"].append({"route": None, "reason": "no_valid_bound_routes"})

    today = date.fromisoformat(selected)
    start = datetime.combine(today, datetime.min.time(), tzinfo=SHANGHAI).astimezone(timezone.utc)
    end = start + timedelta(days=1)
    item_keys = set()
    action_keys = set()
    qq_rows = {"private": {}, "group": {}}
    try:
        result["questions"], result["question_coverage"] = _own_questions(route_rows)
    except Exception:
        result["question_coverage"] = {"status": "unavailable", "bound": len(route_rows), "read": 0,
                                        "unavailable": [{"reason": "question_reader_failed"}]}
    question_index = {(item.get("route"), item.get("question_id"), item.get("revision")): item
                      for item in result["questions"]
                      if isinstance(item.get("route"), str) and isinstance(item.get("question_id"), str)
                      and type(item.get("revision")) is int}
    try:
        desktop_rows, desktop_status, desktop_errors = _owner_desktop_rows(authorize_owner, selected)
        result["coverage"]["independent_sources"]["owner_desktop"] = desktop_status
        any_partial = _record_independent_coverage(result, "owner_desktop", desktop_status, desktop_errors) or any_partial
        for row in desktop_rows:
            source_id = row.get("source_id")
            item = {"revision": row.get("revision"), "summary": row.get("summary"),
                    "state": "saved", "kind": row.get("type", "desktop"),
                    "source_type": "desktop", "created_at": row.get("occurred_at"),
                    "sources": [{"id": source_id, "status": "available"}], "history": [],
                    "applicability": {}, "later_use": [], "route": None,
                    "route_label": "奈的桌面经历", "route_kind": "desktop",
                    "source_kind": row.get("type", "desktop"), "source_id": source_id,
                    "summary_status": row.get("summary_status"),
                    "origin": {"type": "desktop_experience", "label": "奈的桌面经历"},
                    "confirmation": {"status": "saved_unverified", "reason": "这是已保存的经历摘要，不单独证明形成了新知识"},
                    "later_use_status": {"status": "not_observed", "reason": "未核对到同一版本的后续应用"},
                    "correctable": row.get("correctable") is True}
            if row.get("summary_status") == "withheld_original_message":
                item["summary"] = "已保存的经历候选（原始消息不展示）"
                item["confirmation"]["reason"] = "原读取器已隐藏原始消息；该记录不当作学习理解"
            if row.get("correctable") is True and isinstance(source_id, str) and type(row.get("revision")) is int:
                item["correction"] = {"kind": "owner_experience", "scope": "owner_desktop",
                                      "source_id": source_id, "revision": row["revision"]}
            result["items"].append(item)
    except Exception:
        any_partial = True
        result["coverage"]["independent_sources"]["owner_desktop"] = "unavailable"
        result["coverage"]["unavailable"].append({"source": "owner_desktop", "reason": "reader_unavailable"})
    try:
        exploration_rows, exploration_status, exploration_errors = _owner_exploration_rows(authorize_owner, selected)
        result["coverage"]["independent_sources"]["exploration"] = exploration_status
        any_partial = _record_independent_coverage(result, "exploration", exploration_status, exploration_errors) or any_partial
        for row in exploration_rows:
            result["actions"].append({"category": "exploration", "activity_status": "verified_source_record",
                "activity_at": row.get("occurred_at"), "route": None, "route_label": "奈的自主探索",
                "route_kind": "exploration", "origin": {"type": "self_exploration", "label": "奈的自主探索"},
                "source_kind": "exploration", "source_id": row.get("id"),
                "source_fact_excerpt": row.get("source_fact_excerpt", ""),
                "feeling_at_time": row.get("feeling_at_time", ""),
                "follow_up_interest": row.get("follow_up_interest", ""),
                "verification": row.get("verification"),
                "result_claim": "这条记录证明当时有此探索材料，不代表以上摘录就是奈形成的新理解"})
    except Exception:
        any_partial = True
        result["coverage"]["independent_sources"]["exploration"] = "unavailable"
        result["coverage"]["unavailable"].append({"source": "exploration", "reason": "reader_unavailable"})

    for route, label, root, scope in route_rows:
        try:
            code, data = scoped_home.learning_home(project, root, scope, day=selected, now=now)
        except Exception as exc:
            code, data = 503, {"error": type(exc).__name__}
        if code != 200 or not isinstance(data, dict):
            any_partial = True
            result["coverage"]["unavailable"].append({"route": route, "label": label,
                "day": selected, "reason": str(data.get("error", "read_failed"))[:80] if isinstance(data, dict) else "invalid_response"})
            continue
        result["coverage"]["read"] += 1
        if data.get("truncated"):
            result["coverage"]["truncated"].append({"route": route, "day": selected})
        daily = data.get("daily") if isinstance(data.get("daily"), dict) else {}
        raw_agenda = _raw_agenda_for_bound_scope(root, scope)
        candidate_rows = list(data.get("items", [])) if isinstance(data.get("items"), list) else []
        # Scoped home groups tool-origin candidates to avoid counting tool
        # activity twice. The personal view still includes those evidenced
        # candidates, while keeping the grouped activity projection below.
        for group in data.get("tool_groups", []) if isinstance(data.get("tool_groups"), list) else []:
            if isinstance(group, dict) and isinstance(group.get("items"), list):
                candidate_rows.extend(group["items"])
        for item in candidate_rows:
            if not isinstance(item, dict) or not isinstance(item.get("candidate_id"), str):
                continue
            cid = item["candidate_id"]
            identity = (route, cid)
            if identity in item_keys:
                continue
            item_keys.add(identity)
            row = dict(item)
            verified_origin = _verified_origin(project, root, scope, row)
            row["route"] = route
            row["route_label"] = label
            row["route_kind"] = scope.get("kind")
            row["origin"] = verified_origin or {"type": "unknown", "label": "来源待核实"}
            row["confirmation"] = _confirmation(row, daily, raw_agenda, origin_verified=verified_origin is not None)
            row["later_use_status"] = _later_use_status(row)
            result["items"].append(row)
            if verified_origin is None:
                any_partial = True
                result["coverage"]["unavailable"].append({"route": route, "label": label,
                    "day": selected, "reason": "candidate_source_unverified"})

        agenda = data.get("agenda") if isinstance(data.get("agenda"), dict) else {}
        if agenda.get("status") not in {"ok", "empty"} and scope.get("kind") == "group":
            # The scheduled personal agenda is private-scope only. Groups are
            # still read for their bound candidates, but no agenda is expected.
            agenda_capability = "not_applicable"
        elif agenda.get("status") not in {"ok", "empty"}:
            any_partial = True
            result["coverage"]["unavailable"].append({"route": route, "label": label,
                "day": selected, "reason": "agenda_" + str(agenda.get("error", "unavailable"))[:60]})
            agenda_capability = "unavailable"
        else:
            agenda_capability = "available"
            raw_agenda_by_id = {row.get("agenda_id"): row for row in raw_agenda
                                if isinstance(row, dict) and isinstance(row.get("agenda_id"), str)}
            for action in agenda.get("items", []):
                if not isinstance(action, dict):
                    continue
                question_origin, question_sources = _question_action_origin(action, route, question_index)
                question_revision = action.get("question_revision")
                question_id = action.get("question_id")
                history_question = question_index.get((route, question_id, question_revision)) if question_origin else None
                if (history_question is not None
                        and action.get("source_kind") in {"own_question_lead", "own_question_material",
                            "agenda_follow_up", "agenda_entity_review"}
                        and action.get("action_kind") == "public_read"):
                    if action.get("attempt_history_status") == "unverified":
                        history_question["attempt_history_status"] = "unverified"
                    for attempt in action.get("attempt_history", []) if isinstance(action.get("attempt_history"), list) else []:
                        if (not isinstance(attempt, dict) or attempt.get("action_kind") != "public_read"
                                or attempt.get("source") != action.get("url")
                                or attempt.get("question_id") != question_id
                                or attempt.get("question_revision") != question_revision):
                            history_question["attempt_history_status"] = "unverified"
                            continue
                        history_row = {"route": route, "question_id": question_id,
                            "question_revision": question_revision, "source_kind": action["source_kind"],
                            "action_kind": "public_read", "url": action.get("url"),
                            "agenda_id": action.get("agenda_id"), "attempt": attempt}
                        history_question.setdefault("attempt_history", []).append(history_row)
                        history_question.setdefault("attempt_history_status", "ok")
                    if _retryable_read_failure(action):
                        current_failure = {"route": route, "question_id": question_id,
                            "question_revision": question_revision, "source_kind": action["source_kind"],
                            "action_kind": "public_read", "url": action.get("url"),
                            "agenda_id": action.get("agenda_id"), "attempt_count": action.get("attempt_count"),
                            "last_trigger_id": action.get("last_trigger_id"), "result_hash": action.get("result_hash"),
                            "status": action.get("status"), "started_at": action.get("started_at"),
                            "updated_at": action.get("updated_at"), "last_result": action.get("last_result")}
                        history_question.setdefault("current_read_failures", []).append(current_failure)
                status = action.get("status")
                started = action.get("started_at")
                updated = action.get("updated_at")
                retryable_read_failure = _retryable_read_failure(action)
                is_planned = status in {"ready", "retryable", "queued", "pending"} and not retryable_read_failure
                is_completed = status in {"learned", "no_learning", "updated", "no_work", "exhausted"} or retryable_read_failure
                is_ongoing = status in {"claimed", "running"}
                if is_planned:
                    # A ready item is a current-day plan only when its own
                    # agenda update falls on the selected day. Old ready rows
                    # must not reappear as a fresh plan in every daily view.
                    actual_time = updated if _within(updated, start, end) else None
                elif is_completed:
                    # Completed work belongs to its result/update timestamp.
                    actual_time = updated if _within(updated, start, end) else None
                elif is_ongoing:
                    actual_time = updated if _within(updated, start, end) else started if _within(started, start, end) else None
                else:
                    actual_time = None
                if actual_time is None:
                    continue
                aid = action.get("agenda_id") or action.get("item_id")
                identity = (route, aid, "planned" if is_planned else actual_time)
                if identity in action_keys:
                    continue
                action_keys.add(identity)
                row = dict(action)
                row["route"] = route
                row["route_label"] = label
                row["route_kind"] = scope.get("kind")
                raw_action = raw_agenda_by_id.get(aid, {})
                raw_last = raw_action.get("last_result") if isinstance(raw_action, dict) else None
                classify = dict(action)
                if (isinstance(raw_last, dict)
                        and _valid_novelty(raw_last.get("novelty"), raw_last.get("source_sha256"))):
                    classify["novelty"] = raw_last["novelty"]
                row["category"] = "planned" if is_planned else "in_progress" if is_ongoing else _action_kind(classify)
                row["activity_status"] = "in_progress" if is_ongoing else "planned" if is_planned else status
                row["origin"] = question_origin or ({"type": "agenda_action", "label": "个人待办记录"} if row["category"] in {"reading", "discovery", "review", "in_progress"} else {"type": "unknown", "label": "来源待核实"})
                if question_origin and question_sources:
                    row["origin_sources"] = question_sources
                if actual_time:
                    row["activity_at"] = actual_time
                result["actions"].append(row)
        result["coverage"]["capabilities"]["personal_agenda"][route] = agenda_capability

        if scope.get("kind") in {"private", "group"}:
            kind = scope["kind"]
            # A route is represented as a tool entry, never as the learning
            # subject. No online/presence inference is made here.
            qq_rows[kind][route] = {"route": route, "label": label,
                                    "learning_count": sum(1 for item in result["items"]
                                                          if item.get("route") == route
                                                          and item.get("origin", {}).get("type") == "qq_chat")}

    result["items"].sort(key=lambda row: (row.get("created_at", ""), row.get("route") or "",
                                           row.get("candidate_id", row.get("source_id", ""))), reverse=True)
    result["actions"].sort(key=lambda row: (row.get("activity_at", row.get("updated_at", row.get("started_at", ""))), row.get("route") or ""), reverse=True)
    result["tools"]["qq"]["private_chats"] = list(qq_rows["private"].values())
    result["tools"]["qq"]["groups"] = list(qq_rows["group"].values())
    if any_partial:
        result["status"] = "partial"
    elif result["items"] or result["actions"]:
        result["status"] = "ok"
    return 200, result
