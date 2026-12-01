"""Owner-only daily diary capture and idempotent local persistence.

This module is intentionally separate from QQ delivery and from the learning
catalog. It reads only fixed owner-bound projections, writes one row to the
existing owner event database, and atomically creates one local Markdown file.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time
from typing import Any, Callable


UTC = timezone.utc
SHANGHAI = timezone(timedelta(hours=8))
TABLE = "companion_personal_diaries"
EVENT_PREFIX = "diary-daily:nai:"
MAX_SOURCES = 120
MAX_SOURCE_TEXT = 1800
MAX_BUNDLE_CHARS = 46_000
LEASE_SECONDS = 15 * 60
DAY_RE = re.compile(r"^\d{4}-\d\d-\d\d$")


class DiaryError(ValueError):
    """A safe, stable diary error code."""


def _day(value: Any) -> str:
    if not isinstance(value, str) or not DAY_RE.fullmatch(value):
        raise DiaryError("day_invalid")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise DiaryError("day_invalid") from exc
    if parsed.isoformat() != value:
        raise DiaryError("day_invalid")
    return value


def _instant(value: datetime | str | None, *, default_now: bool = False) -> datetime:
    if value is None:
        if not default_now:
            raise DiaryError("time_missing")
        value = datetime.now(UTC)
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise DiaryError("time_invalid") from exc
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise DiaryError("time_timezone_required")
    return value.astimezone(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _project_root() -> Path:
    path = Path(__file__).resolve().parents[2]
    return path


def _plugin_dir() -> Path:
    return _project_root() / "plugins" / "gptniang-core"


def _trusted_binding(profile: str | Path, session_id: str) -> tuple[Path, str, Path]:
    """Require the one configured owner profile/session; never accept group scopes."""
    plugin = _plugin_dir()
    if str(plugin) not in sys.path:
        sys.path.insert(0, str(plugin))
    try:
        import bridge
        expected_profile = Path(bridge.PROFILE_ROOT).resolve(strict=True)
        expected_session = bridge.OWNER_SESSION
    except Exception as exc:
        raise DiaryError("owner_binding_unavailable") from exc
    candidate = Path(profile)
    if (not candidate.is_absolute() or candidate.is_symlink() or not candidate.exists()
            or candidate.resolve(strict=True) != expected_profile
            or session_id != expected_session):
        raise DiaryError("owner_binding_refused")
    event_db = expected_profile / "qq-worker-state" / "companion-events.sqlite"
    if event_db.is_symlink() or not event_db.is_file() or event_db.resolve(strict=True) != event_db:
        raise DiaryError("event_store_unavailable")
    return expected_profile, expected_session, event_db


def _validated_model():
    # The owner implements this sibling module. Lazy loading also makes a
    # half-written sibling harmless to import-time worker startup.
    try:
        model = importlib.import_module("companion_diary_model")
    except Exception as exc:
        raise DiaryError("diary_model_unavailable") from exc
    if not all(callable(getattr(model, key, None)) for key in
               ("generate", "validate_output", "count_diary_words")):
        raise DiaryError("diary_model_contract_invalid")
    return model


def _readers():
    plugin = str(_plugin_dir())
    runtime = str(_project_root() / "tools" / "companion-runtime")
    for path in (plugin, runtime):
        if path not in sys.path:
            sys.path.insert(0, path)
    try:
        import desktop_hook
        import visible_panel
        from persona_personal_learning import personal_learning_home
        from persona_daily_experiences import list_owner_daily_experiences
        from persona_wake_history import wake_history
    except Exception as exc:
        raise DiaryError("owner_readers_unavailable") from exc
    return desktop_hook, visible_panel, personal_learning_home, list_owner_daily_experiences, wake_history


def _date_of(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(SHANGHAI).date().isoformat()
    except (ValueError, OverflowError):
        return None


def _source_text(*parts: Any, limit: int = MAX_SOURCE_TEXT) -> str:
    values = []
    for part in parts:
        if isinstance(part, str):
            value = part.strip()
            if value:
                values.append(value)
        elif isinstance(part, (int, float)) and not isinstance(part, bool):
            values.append(str(part))
    text = "\n".join(values)
    return text[:limit].strip()


def _add_source(sources: list[dict[str, str]], *, source_id: Any, kind: str,
                occurred_at: Any, text: str, status: str, day: str,
                cutoff: datetime, seen: set[str], budget: list[int]) -> bool:
    if not isinstance(source_id, str) or not source_id or len(source_id) > 200 or source_id in seen:
        return False
    if not isinstance(kind, str) or not kind or not isinstance(status, str) or not status:
        return False
    try:
        at = _instant(occurred_at)
    except DiaryError:
        return False
    if at.astimezone(SHANGHAI).date().isoformat() != day or at > cutoff:
        return False
    cleaned = _source_text(text)
    if not cleaned:
        return False
    # Keep headroom for JSON syntax, source IDs, timestamps and coverage.
    cost = len(cleaned) + len(source_id) + len(kind) + len(status) + 100
    if len(sources) >= MAX_SOURCES or budget[0] + cost > 38_000:
        return False
    sources.append({"source_id": source_id, "kind": kind, "occurred_at": _iso(at),
                    "text": cleaned, "status": status})
    budget[0] += cost
    seen.add(source_id)
    return True


def _safe_result_text(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    fields = []
    for key in ("status", "reason", "quote", "understanding", "source_sha256"):
        value = result.get(key)
        if isinstance(value, str) and value:
            fields.append(f"{key}: {value}")
    novelty = result.get("novelty")
    if isinstance(novelty, dict):
        kind = novelty.get("kind")
        delta = novelty.get("delta")
        if isinstance(kind, str):
            fields.append("novelty: " + kind)
        if isinstance(delta, str) and delta:
            fields.append("novelty delta: " + delta)
    return "\n".join(fields)


def _add_learning_home_sources(sources: list[dict[str, str]], data: dict[str, Any],
                               day: str, cutoff: datetime, seen: set[str], budget: list[int]) -> int:
    eligible_group_summaries = 0
    for item in data.get("items", []) if isinstance(data.get("items"), list) else []:
        if not isinstance(item, dict):
            continue
        at = item.get("created_at")
        if _date_of(at) != day:
            continue
        origin = item.get("origin") if isinstance(item.get("origin"), dict) else {}
        if item.get("route_kind") == "group":
            candidate = item.get("candidate_id")
            revision = item.get("revision")
            confirmation = item.get("confirmation") if isinstance(item.get("confirmation"), dict) else {}
            refs = item.get("sources") if isinstance(item.get("sources"), list) else []
            ref_ids = [ref.get("id") for ref in refs if isinstance(ref, dict)
                       and ref.get("status") == "available" and isinstance(ref.get("id"), str)
                       and ref.get("id")]
            # The owner aggregate verifies each candidate against its exact
            # already-bound group source. Only the safe summary and proven
            # source/candidate/revision references enter this private diary.
            if (origin.get("type") != "qq_chat" or not isinstance(candidate, str) or not candidate
                    or type(revision) is not int or revision < 1 or not ref_ids):
                continue
            status = confirmation.get("status") if isinstance(confirmation.get("status"), str) else "saved_unverified"
            text = _source_text(
                "个人学习首页已按绑定群scope与原source核验的奈的群聊经历/学习摘要；未读取群原消息。",
                "候选ID：" + candidate,
                "候选版本：" + str(revision),
                "原来源ID：" + ",".join(ref_ids[:6]),
                "新增性/复习状态：" + status,
                "摘要：" + str(item.get("summary", "")),
                "核验说明：" + str(confirmation.get("reason", "")),
            )
            accepted = _add_source(sources, source_id=f"group-learning:{candidate}:r{revision}",
                                   kind="group_personal_experience", occurred_at=at, text=text,
                                   status=status, day=day, cutoff=cutoff, seen=seen, budget=budget)
            if accepted:
                eligible_group_summaries += 1
            continue
        if item.get("route_kind") == "desktop" or origin.get("type") == "desktop_experience":
            source_id = item.get("source_id")
            revision = item.get("revision")
            if isinstance(source_id, str) and type(revision) is int:
                summary_status = item.get("summary_status")
                text = ("当天桌面经历摘要；读取器隐藏原消息，不能用它还原具体对话。"
                        if summary_status == "withheld_original_message" else
                        _source_text("当天保存的本人桌面经历。", "摘要：" + str(item.get("summary", "")),
                                     "状态：" + str(item.get("state", "saved"))))
                _add_source(sources, source_id=f"desktop-experience:{source_id}:r{revision}",
                            kind="desktop_experience", occurred_at=at, text=text,
                            status="withheld" if summary_status == "withheld_original_message" else "saved_unverified",
                            day=day, cutoff=cutoff, seen=seen, budget=budget)
            continue
        candidate = item.get("candidate_id")
        revision = item.get("revision")
        if not isinstance(candidate, str) or type(revision) is not int:
            continue
        confirmation = item.get("confirmation") if isinstance(item.get("confirmation"), dict) else {}
        status = confirmation.get("status") if isinstance(confirmation.get("status"), str) else "saved_unverified"
        text = _source_text(
            "当天保存的个人经历/学习候选；不自动等同于新学。",
            "类别：" + str(item.get("kind", "unknown")),
            "来源：" + str(item.get("source_type", "unknown")),
            "状态：" + status,
            "摘要：" + str(item.get("summary", "")),
            "来源判断：" + str(confirmation.get("reason", "")),
        )
        _add_source(sources, source_id=f"learning:{candidate}:r{revision}", kind="learning_candidate",
                    occurred_at=at, text=text, status=status, day=day, cutoff=cutoff, seen=seen, budget=budget)

    for action in data.get("actions", []) if isinstance(data.get("actions"), list) else []:
        if not isinstance(action, dict):
            continue
        if action.get("route_kind") == "group":
            continue
        if action.get("source_kind") in {"exploration", "desktop"}:
            continue
        at = action.get("activity_at") or action.get("updated_at") or action.get("started_at")
        if _date_of(at) != day:
            continue
        action_id = action.get("agenda_id") or action.get("item_id") or action.get("source_id")
        if not isinstance(action_id, str) or not action_id:
            continue
        result = action.get("last_result")
        text = _source_text(
            "当天个人学习/行动记录。",
            "动作：" + str(action.get("action_kind", action.get("category", "unknown"))),
            "状态：" + str(action.get("activity_status", action.get("status", "unknown"))),
            "问题：" + str(action.get("question", "")),
            _safe_result_text(result),
        )
        status = str(action.get("activity_status", action.get("status", "unknown")))[:80]
        stamp = str(at)[:40]
        _add_source(sources, source_id=f"agenda:{action_id}:{stamp}", kind="personal_action",
                    occurred_at=at, text=text, status=status, day=day, cutoff=cutoff, seen=seen, budget=budget)

    for question in data.get("questions", []) if isinstance(data.get("questions"), list) else []:
        if not isinstance(question, dict):
            continue
        if question.get("route_kind") == "group":
            continue
        at = question.get("updated_at")
        if _date_of(at) != day:
            continue
        qid = question.get("question_id")
        revision = question.get("revision")
        if not isinstance(qid, str) or type(revision) is not int:
            continue
        first_at = question.get("first_occurred_at")
        text = _source_text(
            "当天更新的本人未解问题；首次留下时间另列，不表示问题今天才出现。",
            "原始日期：" + str(first_at or "unknown"),
            "问题：" + str(question.get("question", "")),
            "当前状态：" + str(question.get("state", "unknown")),
            "最新动作：" + str(question.get("latest_progress", "")),
        )
        _add_source(sources, source_id=f"question:{qid}:r{revision}:{at}", kind="own_question_update",
                    occurred_at=at, text=text, status=str(question.get("state", "unknown")),
                    day=day, cutoff=cutoff, seen=seen, budget=budget)

    daily = data.get("daily") if isinstance(data.get("daily"), dict) else {}
    daily_status = daily.get("status")
    if daily_status not in {None, "not_started", "not_scheduled_for_scope", "not_scheduled"}:
        at = daily.get("updated_at")
        if _date_of(at) == day:
            daily_id = f"daily-learning:{day}:{daily.get('event_id') or daily.get('candidate_id') or daily_status}"
            decision = daily.get("decision") if isinstance(daily.get("decision"), dict) else {}
            text = _source_text(
                "当天每日学习的原执行记录。",
                "问题：" + str(daily.get("question", "")),
                "材料标题：" + str(daily.get("source_title", "")),
                "摘录：" + str(daily.get("quote", "")),
                "理解：" + str(daily.get("understanding", "")),
                "原因：" + str(daily.get("reason", "")),
                "执行状态：" + str(daily_status),
                "新颖性：" + str((decision.get("novelty") or {}).get("kind", "unverified"))
                if isinstance(decision.get("novelty"), dict) else "新颖性：unverified",
            )
            _add_source(sources, source_id=daily_id, kind="daily_learning", occurred_at=at,
                        text=text, status=str(daily_status), day=day, cutoff=cutoff, seen=seen, budget=budget)
    return eligible_group_summaries


def _add_owner_daily_experiences(sources: list[dict[str, str]], data: dict[str, Any], day: str,
                                 cutoff: datetime, seen: set[str], budget: list[int]) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {"status": "unavailable", "count": 0, "errors": ["invalid_reader_response"]}
    status = data.get("status") if isinstance(data.get("status"), str) else "unavailable"
    rows = data.get("items") if isinstance(data.get("items"), list) else []
    count = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        at, source_id, revision, scope = (row.get("occurred_at"), row.get("source_id"),
                                          row.get("revision"), row.get("scope"))
        if (scope not in {"owner_private", "owner_desktop"} or _date_of(at) != day
                or not isinstance(source_id, str) or not source_id
                or type(revision) is not int or revision < 1):
            continue
        withheld = row.get("summary_status") == "withheld_original_message"
        text = _source_text(
            "本人当日已结算的个人经历摘要；读取器不提供原始聊天消息。",
            "来源范围：" + scope,
            "来源事件ID：" + source_id,
            "经历候选版本：" + str(revision),
            "类别：" + str(row.get("type", "unknown")),
            "记录状态：" + str(row.get("settlement_reason", "historical_reason_unavailable")),
            "摘要：" + ("原文与摘要相同，原读取器已隐藏消息内容。" if withheld else str(row.get("summary", ""))),
        )
        if _add_source(sources, source_id=f"personal-experience:{source_id}:r{revision}",
                       kind="personal_experience", occurred_at=at, text=text,
                       status="withheld_summary" if withheld else str(row.get("settlement_reason", "saved_summary")),
                       day=day, cutoff=cutoff, seen=seen, budget=budget):
            count += 1
    errors = data.get("errors") if isinstance(data.get("errors"), list) else []
    return {"status": status, "count": count, "errors": [str(e)[:80] for e in errors[:8]]}


def _add_accepted_assistant_replies(sources: list[dict[str, str]], data: dict[str, Any], day: str,
                                    cutoff: datetime, seen: set[str], budget: list[int]) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {"status": "unavailable", "scopes_read": 0, "count": 0,
                "per_scope_limit": 8, "total_limit": 36, "errors": ["invalid_reader_response"]}
    rows = data.get("items") if isinstance(data.get("items"), list) else []
    accepted = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        scope_label = row.get("scope_label")
        source_id = row.get("source_id")
        at = row.get("source_at")
        content = row.get("content")
        digest = row.get("digest")
        receipt_id = row.get("receipt_id")
        if (not isinstance(scope_label, str) or not isinstance(source_id, str)
                or not isinstance(at, str) or not isinstance(content, str)
                or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or _date_of(at) != day):
            continue
        excerpt = content.strip()
        truncation = ""
        if len(excerpt) > 1320:
            excerpt = excerpt[:1320] + "……（发言尾部省略）"
            truncation = "长发言已截断"
        text = _source_text(
            "以下只证明奈在该会话实际说过这些话，不独立证明其中外部事实、学习结论或任务已成功。",
            "已受理发言来源ID：" + source_id,
            "会话：" + scope_label,
            "受理回执：accepted" + (" / " + receipt_id if isinstance(receipt_id, str) and receipt_id else ""),
            "记录SHA256：" + digest,
            "发言摘录：" + excerpt,
            truncation,
        )
        accepted.append((at, scope_label, source_id, digest, text))
    accepted.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
    emitted = 0
    for at, scope_label, source_id, digest, text in accepted[:36]:
        stable = hashlib.sha256((scope_label + "\0" + source_id + "\0" + digest).encode("utf-8")).hexdigest()[:32]
        if _add_source(sources, source_id=f"accepted-reply:{stable}", kind="accepted_assistant_reply",
                       occurred_at=at, text=text, status="accepted_reply_not_fact_verification",
                       day=day, cutoff=cutoff, seen=seen, budget=budget):
            emitted += 1
    errors = data.get("errors") if isinstance(data.get("errors"), list) else []
    status = data.get("status") if isinstance(data.get("status"), str) else "unavailable"
    return {"status": status, "scopes_bound": data.get("scopes_bound", 0),
            "scopes_read": data.get("scopes_read", 0), "count": emitted,
            "per_scope_limit": 8, "total_limit": 36,
            "retention": "现存conversation_records的每scope最多120行尾部，不代表更早的完整历史",
            "errors": [str(error)[:80] for error in errors[:8]]}


def _add_wake_sources(sources: list[dict[str, str]], wake: dict[str, Any], day: str,
                      cutoff: datetime, seen: set[str], budget: list[int]) -> None:
    rules = wake.get("rules") if isinstance(wake.get("rules"), dict) else {}
    if rules.get("state") == "recorded" and wake.get("day") == day:
        updated = rules.get("updated_at")
        mood_text = _source_text(
            "本人当日心情账本状态；这是数值状态，不等同于自然语言自述。",
            "记录状态：" + str(rules.get("state")),
            "当日变化版本：" + str(rules.get("version", "unknown")),
            "当前值：" + str(rules.get("current_mood", "unknown")),
        )
        _add_source(sources, source_id=f"daily-mood:{day}:v{rules.get('version', 'unknown')}",
                    kind="mood_state", occurred_at=updated, text=mood_text,
                    status="recorded_not_self_report", day=day, cutoff=cutoff, seen=seen, budget=budget)

    silent_wakes: list[tuple[str, str]] = []
    for roll in wake.get("rolls", []) if isinstance(wake.get("rolls"), list) else []:
        if not isinstance(roll, dict) or roll.get("woke") is not True:
            continue
        dice_id = roll.get("dice_id")
        at = roll.get("created_at")
        if not isinstance(dice_id, str) or _date_of(at) != day:
            continue
        try:
            occurred = _instant(at)
        except DiaryError:
            continue
        if occurred > cutoff:
            continue
        activity = roll.get("activity") if isinstance(roll.get("activity"), dict) else {}
        action = roll.get("action") if isinstance(roll.get("action"), dict) else {}
        activity_text = []
        for key in ("kind", "focus", "reason"):
            value = activity.get(key)
            if isinstance(value, str) and value:
                activity_text.append(f"内部活动{key}：{value}")
        decision_outcome = activity.get("decision_outcome")
        if isinstance(decision_outcome, dict):
            for key in ("status", "reason", "code"):
                value = decision_outcome.get(key)
                if isinstance(value, str) and value:
                    activity_text.append(f"执行结果{key}：{value}")
        outcome = activity.get("result")
        if isinstance(outcome, dict):
            activity_text.append("任务结果：" + _safe_result_text(outcome))
        has_internal_work = bool(activity_text)
        for key in ("role_choice", "delivery_status"):
            value = action.get(key)
            if isinstance(value, str) and value:
                activity_text.append(f"同轮决定{key}：{value}")
        if action.get("role_choice") == "silent" and not has_internal_work:
            silent_wakes.append((dice_id, _iso(occurred)))
            continue
        text = _source_text(
            "当天发生的实际个人唤醒，不代表对外发过消息。",
            "触发状态：" + str(roll.get("trigger", {}).get("state", "unknown")
                              if isinstance(roll.get("trigger"), dict) else "unknown"),
            "记录到的内部选择/行动：" + ("；".join(activity_text) if activity_text else "没有可核实的后续行动详情"),
        )
        trigger = roll.get("trigger") if isinstance(roll.get("trigger"), dict) else {}
        status = str(trigger.get("state", "unknown"))
        _add_source(sources, source_id=f"mood-wake:{dice_id}", kind="actual_wake",
                    occurred_at=at, text=text, status=status, day=day, cutoff=cutoff, seen=seen, budget=budget)
    if silent_wakes:
        silent_wakes.sort(key=lambda value: (value[1], value[0]))
        digest = hashlib.sha256(json.dumps(silent_wakes, separators=(",", ":")).encode("utf-8")).hexdigest()
        id_values = [value[0] for value in silent_wakes]
        id_text = ",".join(id_values)
        if len(id_text) > 1450:
            compact = []
            size = 0
            for value in id_values:
                extra = len(value) + (1 if compact else 0)
                if size + extra > 1300:
                    break
                compact.append(value)
                size += extra
            id_text = ",".join(compact) + f"…（另{len(id_values) - len(compact)}条见摘要哈希）"
        first, last = silent_wakes[0][1], silent_wakes[-1][1]
        summary = _source_text(
            "当日无实际后续行动详情的静默唤醒汇总；这只是内部轮次，不代表不同的生活经历。",
            f"记录数：{len(silent_wakes)}；时间范围：{first} 至 {last}",
            "原骰点ID：" + id_text,
            "稳定摘要SHA256：" + digest,
        )
        _add_source(sources, source_id=f"mood-wake-summary:{day}:{digest[:16]}", kind="actual_wake_summary",
                    occurred_at=last, text=summary, status="aggregated_internal_silent_wakes",
                    day=day, cutoff=cutoff, seen=seen, budget=budget)


def _build_from_projections(day: str, cutoff: datetime, learning: dict[str, Any],
                            wake: dict[str, Any], daily_experiences: dict[str, Any] | None = None,
                            assistant_replies: dict[str, Any] | None = None) -> dict[str, Any]:
    sources: list[dict[str, str]] = []
    seen: set[str] = set()
    budget = [0]
    group_count = _add_learning_home_sources(sources, learning, day, cutoff, seen, budget)
    daily_coverage = _add_owner_daily_experiences(sources, daily_experiences or {}, day, cutoff, seen, budget)
    reply_coverage = _add_accepted_assistant_replies(sources, assistant_replies or {}, day, cutoff, seen, budget)

    # The personal-learning reader adds verified self-exploration entries to
    # actions; raw group messages and other private routes are never projected.
    for action in learning.get("actions", []) if isinstance(learning.get("actions"), list) else []:
        if not isinstance(action, dict) or action.get("source_kind") not in {"exploration", "desktop"}:
            continue
        at = action.get("activity_at")
        if _date_of(at) != day:
            continue
        sid = action.get("source_id")
        if not isinstance(sid, str) or not sid:
            continue
        text = _source_text(
            "当天有据可核的本人桌面/探索经历记录。",
            "来源类别：" + str(action.get("source_kind")),
            "事实摘录：" + str(action.get("source_fact_excerpt", "")),
            "当时感受：" + str(action.get("feeling_at_time", "")),
            "后续兴趣：" + str(action.get("follow_up_interest", "")),
            "活动状态：" + str(action.get("activity_status", "verified_source_record")),
        )
        _add_source(sources, source_id=f"experience:{sid}", kind=str(action.get("source_kind")),
                    occurred_at=at, text=text, status=str(action.get("verification", action.get("activity_status", "verified"))),
                    day=day, cutoff=cutoff, seen=seen, budget=budget)
    _add_wake_sources(sources, wake, day, cutoff, seen, budget)

    group_bound = int(learning.get("_diary_group_bound", 0))
    group_read = int(learning.get("_diary_group_read", 0))
    group_status = ("not_bound" if group_bound == 0 else
                    "partial" if group_read < group_bound else "read")
    learning_cov = learning.get("coverage") if isinstance(learning.get("coverage"), dict) else {}
    question_cov = learning.get("question_coverage") if isinstance(learning.get("question_coverage"), dict) else {}
    coverage = [
        {"source": "personal_learning_home_owner_and_bound_groups", "status": str(learning.get("status", "unavailable")),
         "bound": learning_cov.get("bound", 0), "read": learning_cov.get("read", 0),
         "unavailable": learning_cov.get("unavailable", [])[:16]
         if isinstance(learning_cov.get("unavailable"), list) else [],
         "unverifiable": learning_cov.get("unverifiable", [])[:8]
         if isinstance(learning_cov.get("unverifiable"), list) else [],
         "truncated": learning_cov.get("truncated", [])[:8]
         if isinstance(learning_cov.get("truncated"), list) else [],
         "independent_sources": learning_cov.get("independent_sources", {}),
         "question_coverage": {key: question_cov.get(key) for key in ("status", "bound", "read", "unavailable")}},
        {"source": "owner_wake_history", "status": str(wake.get("status", "unavailable")),
         "errors": wake.get("errors", [])[:12] if isinstance(wake.get("errors"), list) else []},
        {"source": "owner_daily_experiences", **daily_coverage},
        {"source": "accepted_assistant_replies", **reply_coverage},
        {"source": "bound_group_personal_summaries", "status": group_status,
         "bound": group_bound, "read": group_read, "eligible_summaries": group_count,
         "reason": "仅纳入同scope核验的个人候选摘要；未读取群原消息"},
    ]
    bundle = {"schema": "nai-diary-input-v1", "day": day, "time_zone": "Asia/Shanghai",
              "cutoff_at": _iso(cutoff), "sources": sources, "coverage": coverage}
    try:
        model = _validated_model()
        model.validate_bundle(bundle)
    except DiaryError:
        raise
    except Exception as exc:
        raise DiaryError("diary_bundle_invalid") from exc
    if len(json.dumps(bundle, ensure_ascii=False)) > MAX_BUNDLE_CHARS:
        raise DiaryError("diary_bundle_too_large")
    return bundle


def _collect_projections(profile: Path, session_id: str, day: str,
                         cutoff: datetime) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    desktop, panel, learning_home, list_daily_experiences, wake_history = _readers()
    if (Path(desktop.PROFILE_ROOT).resolve(strict=True) != profile
            or desktop.OWNER_SESSION_ID != session_id):
        raise DiaryError("owner_binding_refused")
    try:
        routes = panel._learning_routes()
    except Exception as exc:
        raise DiaryError("owner_route_unavailable") from exc
    owner = routes.get("owner") if isinstance(routes, dict) else None
    if (not isinstance(owner, (tuple, list)) or len(owner) != 3
            or not isinstance(owner[2], dict)
            or owner[2].get("kind") != "private"
            or owner[2].get("sessionId") != session_id):
        raise DiaryError("owner_private_route_unavailable")
    owner_scope = owner[2]
    selected_routes = {"owner": owner}
    group_keys = set()
    group_base = profile / "group-routes"
    try:
        canonical_group_base = group_base.resolve(strict=True)
    except (OSError, RuntimeError):
        canonical_group_base = None
    for key, value in routes.items():
        if key == "owner" or not isinstance(key, str) or not isinstance(value, (tuple, list)) or len(value) != 3:
            continue
        label, route_root, scope = value
        try:
            path = Path(route_root)
            resolved = path.resolve(strict=True)
            bound_group_root = (canonical_group_base is not None and not path.is_symlink()
                                and resolved == path.absolute() and resolved.parent == canonical_group_base)
        except (OSError, TypeError, ValueError):
            bound_group_root = False
        required_scope_text = ("sessionId", "personaId", "conversationId", "botId")
        scope_valid = (isinstance(scope, dict) and scope.get("kind") == "group"
                       and all(isinstance(scope.get(field), str) and scope[field] for field in required_scope_text)
                       and scope.get("personaId") == owner_scope.get("personaId"))
        if (bound_group_root and isinstance(label, str) and scope_valid):
            selected_routes[key] = value
            group_keys.add(key)
    def authorize_owner() -> bool:
        return Path(desktop.PROFILE_ROOT).resolve(strict=True) == profile and desktop.OWNER_SESSION_ID == session_id
    code, learning = learning_home(_project_root(), selected_routes, day=day, now=cutoff,
                                   authorize_owner=authorize_owner)
    if code != 200 or not isinstance(learning, dict):
        raise DiaryError("personal_learning_projection_unavailable")
    learning_coverage = learning.get("coverage") if isinstance(learning.get("coverage"), dict) else {}
    unavailable = learning_coverage.get("unavailable") if isinstance(learning_coverage.get("unavailable"), list) else []
    unavailable_groups = {row.get("route") for row in unavailable if isinstance(row, dict)
                          and row.get("route") in group_keys}
    learning["_diary_group_bound"] = len(group_keys)
    learning["_diary_group_read"] = max(0, len(group_keys) - len(unavailable_groups))

    daily_items = []
    daily_errors = []
    daily_status = "empty"
    cursor = None
    cursors = set()
    last_seen_at = None
    unknown_time = 0
    for _ in range(100):  # bounded by the reader's fixed 10,000-row ceiling
        page = list_daily_experiences(authorize_owner=authorize_owner, cursor=cursor, page_size=20)
        if not isinstance(page, dict) or page.get("status") not in {"ok", "empty"}:
            daily_status = str(page.get("status", "unavailable")) if isinstance(page, dict) else "unavailable"
            daily_errors.extend(page.get("errors", []) if isinstance(page, dict) and isinstance(page.get("errors"), list) else [])
            break
        rows = page.get("items", []) if isinstance(page.get("items"), list) else []
        if rows:
            daily_status = "ok"
        page_times = []
        for row in rows:
            at = row.get("occurred_at") if isinstance(row, dict) else None
            try:
                parsed = _instant(at)
            except DiaryError:
                unknown_time += 1
                continue
            page_times.append(parsed)
            if parsed.astimezone(SHANGHAI).date().isoformat() == day and parsed <= cutoff:
                daily_items.append(row)
        monotonic = all(left >= right for left, right in zip(page_times, page_times[1:]))
        if last_seen_at is not None and page_times and last_seen_at < page_times[0]:
            monotonic = False
        if not monotonic:
            daily_status = "partial"
            daily_errors.append("reader_order_unverified")
        if page_times:
            last_seen_at = page_times[-1]
        daily_errors.extend(page.get("errors", []) if isinstance(page.get("errors"), list) else [])
        cursor = page.get("next_cursor")
        # The fixed reader sorts newest first. Once a validated ordered page
        # crosses before the selected Shanghai date, older rows cannot belong
        # to this day and need not be read into memory.
        if monotonic and page_times and page_times[0].astimezone(SHANGHAI).date().isoformat() < day:
            break
        if not cursor:
            break
        if cursor in cursors:
            daily_status = "partial"
            daily_errors.append("cursor_repeated")
            break
        cursors.add(cursor)
    else:
        daily_status = "partial"
        daily_errors.append("page_limit_reached")
    if unknown_time:
        daily_status = "partial"
        daily_errors.append(f"{unknown_time}_records_without_occurrence_time")
    daily_experiences = {"status": daily_status, "items": daily_items, "errors": daily_errors}
    wake_code, wake = wake_history(_project_root(), profile, day)
    if wake_code != 200 or not isinstance(wake, dict):
        wake = {"status": "unavailable", "errors": ["wake_history_unavailable"], "rolls": []}
    assistant_replies = _collect_accepted_assistant_replies(profile, session_id, owner,
                                                            {key: selected_routes[key] for key in group_keys},
                                                            day, cutoff)
    return learning, wake, daily_experiences, assistant_replies


def build_bundle(profile: str | Path, session_id: str, day: str,
                 *, now: datetime | str | None = None) -> dict[str, Any]:
    """Build the validated, Shanghai-day owner bundle without writing data."""
    day = _day(day)
    profile_root, bound_session, _ = _trusted_binding(profile, session_id)
    cutoff = _instant(now, default_now=True)
    if cutoff.astimezone(SHANGHAI).date().isoformat() != day:
        raise DiaryError("bundle_cutoff_day_mismatch")
    learning, wake, daily_experiences, assistant_replies = _collect_projections(profile_root, bound_session, day, cutoff)
    return _build_from_projections(day, cutoff, learning, wake, daily_experiences, assistant_replies)


def _safe_db(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if path.is_symlink() or not path.is_file() or path.resolve(strict=True) != path:
        raise DiaryError("event_store_unavailable")
    if readonly:
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)
        conn.execute("PRAGMA query_only=ON")
    else:
        conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE} (
        local_date TEXT PRIMARY KEY,
        event_id TEXT NOT NULL UNIQUE,
        session_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('collecting','generating','checkpoint','completed','failed')),
        claim_id TEXT,
        lease_until TEXT,
        cutoff_at TEXT,
        input_hash TEXT,
        checkpoint_sha256 TEXT,
        checkpoint_path TEXT,
        body_sha256 TEXT,
        word_count INTEGER,
        relative_path TEXT,
        failure_code TEXT,
        generation_attempts INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""")
    columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{TABLE}")')}
    if "cutoff_at" not in columns:
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN cutoff_at TEXT")


def _table_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone() is not None


def _diary_dir(profile: Path, *, create: bool) -> Path:
    base = profile / "persona-runtime"
    target = base / "diary"
    for path in (base, target):
        if path.exists() and (path.is_symlink() or not path.is_dir() or path.resolve(strict=True) != path):
            raise DiaryError("diary_path_unsafe")
        if not path.exists() and create:
            path.mkdir()
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass
    if not target.exists():
        raise DiaryError("diary_path_missing")
    if target.resolve(strict=True) != target or target.is_symlink():
        raise DiaryError("diary_path_unsafe")
    return target


def _checkpoint_path(profile: Path, day: str, *, create: bool) -> Path:
    directory = _diary_dir(profile, create=create)
    path = directory / f".{day}.checkpoint.json"
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.resolve(strict=True) != path)):
        raise DiaryError("diary_checkpoint_unsafe")
    return path


def _checkpoint_payload(profile: Path, day: str, session_id: str,
                        row: sqlite3.Row) -> dict[str, Any] | None:
    try:
        expected_path = f"persona-runtime/diary/.{day}.checkpoint.json"
        if row["checkpoint_path"] != expected_path or not row["checkpoint_sha256"]:
            return None
        raw = _checkpoint_path(profile, day, create=False).read_bytes()
        if hashlib.sha256(raw).hexdigest() != row["checkpoint_sha256"]:
            return None
        value = json.loads(raw.decode("utf-8"))
        if (not isinstance(value, dict) or value.get("schema") != "nai-diary-checkpoint-v1"
                or value.get("day") != day or value.get("session_id") != session_id
                or value.get("input_hash") != row["input_hash"]
                or not isinstance(value.get("bundle"), dict) or not isinstance(value.get("output"), dict)):
            return None
        model = _validated_model()
        model.validate_bundle(value["bundle"])
        value["output"] = model.validate_output(value["output"], value["bundle"])
        return value
    except (OSError, ValueError, TypeError, DiaryError):
        return None


def _markdown(day: str, value: dict[str, Any], bundle: dict[str, Any]) -> tuple[str, str, int]:
    model = _validated_model()
    validated = model.validate_output(value, bundle)
    words = model.count_diary_words(validated["body"])
    source_map = {entry["source_id"]: entry for entry in bundle["sources"]}
    lines = [f"# {validated['title']}", "", validated["body"].strip(), "", "---", "",
             f"日期：{day}（Asia/Shanghai）", "", "来源记录："]
    for source_id in validated["source_ids"]:
        source = source_map[source_id]
        lines.append(f"- `{source_id}` · {source['kind']} · {source['occurred_at']} · {source['status']}")
    lines.extend(["", "覆盖与限制："])
    for entry in bundle["coverage"]:
        lines.append(f"- {entry['source']}：{entry['status']}")
    for limitation in validated["limitations"]:
        lines.append(f"- {limitation}")
    content = "\n".join(lines).rstrip() + "\n"
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return content, digest, words


def _atomic_create(path: Path, content: str, expected_hash: str) -> None:
    if path.is_symlink():
        raise DiaryError("diary_file_unsafe")
    data = content.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    if digest != expected_hash:
        raise DiaryError("diary_hash_mismatch")
    if path.exists():
        if not path.is_file() or path.resolve(strict=True) != path:
            raise DiaryError("diary_file_unsafe")
        existing = hashlib.sha256(path.read_bytes()).hexdigest()
        if existing == expected_hash:
            return
        raise DiaryError("diary_existing_file_conflict")
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    fd = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected_hash:
                raise DiaryError("diary_existing_file_conflict")
        except OSError as exc:
            if path.exists() and path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == expected_hash:
                pass
            else:
                raise DiaryError("diary_atomic_write_failed") from exc
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            temporary.unlink()
        except OSError:
            pass


def _safe_summary(row: sqlite3.Row, *, state: str | None = None) -> dict[str, Any]:
    result = {"status": state or row["state"], "day": row["local_date"],
              "event_id": row["event_id"], "relative_path": row["relative_path"],
              "body_sha256": row["body_sha256"], "word_count": row["word_count"],
              "reason": row["failure_code"]}
    result = {key: value for key, value in result.items() if value is not None}
    if result.get("status") == "in_progress":
        result["status"] = "running"
    elif result.get("status") == "collecting" or result.get("status") == "generating":
        result["status"] = "running"
    elif result.get("status") == "checkpoint":
        result["status"] = "pending"
    return result


def _read_row(conn: sqlite3.Connection, day: str) -> sqlite3.Row | None:
    return conn.execute(f"SELECT * FROM {TABLE} WHERE local_date=?", (day,)).fetchone()


def _owner_fifo_scope(profile: Path, session_id: str) -> str | None:
    """Resolve only the exact owner-private internal FIFO scope."""
    try:
        plugin = str(_plugin_dir())
        if plugin not in sys.path:
            sys.path.insert(0, plugin)
        from persona_status import _read_status_record
        route = _read_status_record(profile / "qq-private.json", 65536)
        worker = _read_status_record(profile / "worker-private.json", 65536)
        if (route.get("thread_id") != session_id or worker.get("thread_id") != session_id
                or not re.fullmatch(r"[1-9]\d*", str(route.get("master_qq", "")))
                or not re.fullmatch(r"[1-9]\d*", str(route.get("bot_qq", "")))):
            return None
        return f"private-internal:{session_id}:{route['master_qq']}:{route['bot_qq']}"
    except Exception:
        return None


def _read_accepted_assistant_rows(database: Path, *, scope_key: str, bot_id: str,
                                  day: str, cutoff: datetime, scope_label: str) -> list[dict[str, Any]]:
    if database.is_symlink() or not database.is_file() or database.resolve(strict=True) != database:
        raise DiaryError("assistant_ledger_unavailable")
    start = datetime.combine(date.fromisoformat(day), datetime.min.time(), tzinfo=SHANGHAI).astimezone(UTC)
    end = start + timedelta(days=1)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_records'").fetchone()
        if not exists:
            raise DiaryError("assistant_episode_table_missing")
        columns = {row[1] for row in conn.execute('PRAGMA table_info("conversation_records")')}
        required = {"scope_key", "source_id", "digest", "source_digest", "sender_id", "role",
                    "content", "source_at", "media_file", "receipt_json"}
        if not required <= columns:
            raise DiaryError("assistant_episode_schema_unavailable")
        rows = conn.execute("""SELECT source_id,digest,source_digest,sender_id,role,content,source_at,
                    media_file,receipt_json FROM conversation_records
                WHERE scope_key=? AND role='assistant' AND sender_id=? AND source_at>=? AND source_at<?
                ORDER BY source_at DESC,source_id DESC LIMIT 120""",
                            (scope_key, bot_id, _iso(start), _iso(end))).fetchall()
    valid = []
    for row in rows:
        source_id, digest, source_digest = row["source_id"], row["digest"], row["source_digest"]
        sender, role, content, at = row["sender_id"], row["role"], row["content"], row["source_at"]
        media, receipt_json = row["media_file"], row["receipt_json"]
        if (not isinstance(source_id, str) or not source_id.startswith("reply:")
                or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
                or not isinstance(source_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", source_digest)
                or sender != bot_id or role != "assistant" or not isinstance(content, str)
                or len(content) > 12000 or not isinstance(at, str) or _date_of(at) != day):
            continue
        try:
            receipt = json.loads(receipt_json) if isinstance(receipt_json, str) else None
            if (not isinstance(receipt, dict) or set(receipt) != {"status", "receiptId"}
                    or receipt.get("status") != "accepted"
                    or receipt.get("receiptId") is not None and not isinstance(receipt.get("receiptId"), str)):
                continue
            canonical_receipt = json.dumps({"status": "accepted", "receiptId": receipt.get("receiptId")},
                                           ensure_ascii=False, separators=(",", ":"))
            if canonical_receipt != receipt_json:
                continue
            expected = hashlib.sha256(json.dumps(
                [source_digest, sender, role, content, media, receipt_json],
                ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
            if expected != digest:
                continue
            occurred = _instant(at)
            if occurred > cutoff:
                continue
        except (ValueError, TypeError, DiaryError):
            continue
        valid.append({"scope_label": scope_label, "source_id": source_id, "digest": digest,
                      "source_at": at, "content": content, "receipt_id": receipt.get("receiptId")})
    valid.sort(key=lambda value: (value["source_at"], value["source_id"]), reverse=True)
    return valid[:8]


def _collect_accepted_assistant_replies(profile: Path, session_id: str, owner: tuple | list,
                                        group_routes: dict[str, tuple | list], day: str,
                                        cutoff: datetime) -> dict[str, Any]:
    """Read only current-day accepted assistant reply rows from exact bound ledgers."""
    try:
        plugin = str(_plugin_dir())
        runtime_path = str(_project_root() / "tools" / "companion-runtime")
        for path in (plugin, runtime_path):
            if path not in sys.path:
                sys.path.insert(0, path)
        from companion_visible_agent import AgentRuntime, _admitted_private_runtime
        from bridge import PROJECT_ROOT
    except Exception:
        return {"status": "unavailable", "scopes_bound": 1 + len(group_routes), "scopes_read": 0,
                "items": [], "errors": ["assistant_runtime_unavailable"]}
    items: list[dict[str, Any]] = []
    errors: list[str] = []
    scopes_read = 0
    owner_scope = owner[2] if isinstance(owner, (tuple, list)) and len(owner) == 3 else {}
    try:
        runtime = _admitted_private_runtime(profile, session_id, read_only=True)
        identity = runtime._private_identity or {}
        if (identity.get("session_id") != session_id or identity.get("peer_id") != owner_scope.get("conversationId")
                or identity.get("bot_id") != owner_scope.get("botId")):
            raise DiaryError("owner_reply_binding_mismatch")
        scope_key = f"private:{session_id}:{identity['peer_id']}:{identity['bot_id']}"
        items.extend(_read_accepted_assistant_rows(runtime.db_path, scope_key=scope_key,
                     bot_id=identity["bot_id"], day=day, cutoff=cutoff, scope_label="owner_private"))
        scopes_read += 1
    except Exception:
        errors.append("owner_reply_ledger_unavailable")

    for route_key, value in group_routes.items():
        try:
            if not isinstance(value, (tuple, list)) or len(value) != 3:
                raise DiaryError("group_reply_binding_invalid")
            _, route_root, scope = value
            runtime = AgentRuntime(PROJECT_ROOT, profile, "group", route_key, read_only=True)
            identity = runtime._group_identity or {}
            if (runtime.runtime_root != Path(route_root).resolve(strict=True)
                    or identity.get("session_id") != scope.get("sessionId")
                    or identity.get("group_id") != scope.get("conversationId")
                    or identity.get("bot_qq") != scope.get("botId")):
                raise DiaryError("group_reply_binding_mismatch")
            scope_key = f"group:{identity['session_id']}:{identity['group_id']}:{identity['bot_qq']}"
            items.extend(_read_accepted_assistant_rows(runtime.db_path, scope_key=scope_key,
                         bot_id=identity["bot_qq"], day=day, cutoff=cutoff,
                         scope_label=f"bound_group:{route_key}"))
            scopes_read += 1
        except Exception:
            errors.append("bound_group_reply_ledger_unavailable")
    items.sort(key=lambda value: (value["source_at"], value["scope_label"], value["source_id"]), reverse=True)
    limited = items[:36]
    return {"status": "partial" if errors else "ok", "scopes_bound": 1 + len(group_routes),
            "scopes_read": scopes_read, "items": limited,
            "errors": errors[:8], "total_cap_reached": len(items) > len(limited)}


def _started_fifo_cutoff(conn: sqlite3.Connection, profile: Path, session_id: str,
                         day: str) -> str | None:
    """Return the cutoff only for this owner's already-started natural diary event."""
    scope = _owner_fifo_scope(profile, session_id)
    if not scope:
        return None
    try:
        columns = {row[1] for row in conn.execute('PRAGMA table_info("companion_event_fifo")')}
        required = {"event_id", "kind", "source_ref", "created_at", "state", "scope"}
        if not required <= columns:
            return None
        row = conn.execute("""SELECT event_id,kind,source_ref,created_at,state
            FROM companion_event_fifo WHERE scope=? AND event_id=? LIMIT 1""",
                           (scope, EVENT_PREFIX + day)).fetchone()
        # The Python helper is called only after the original owner FIFO has
        # admitted this event. A queued row is not an execution authorization.
        if (row is None or row["event_id"] != EVENT_PREFIX + day or row["kind"] != "diary_daily"
                or row["source_ref"] != day or row["state"] != "started"):
            return None
        created = _instant(row["created_at"])
        local = created.astimezone(SHANGHAI)
        if local.date().isoformat() != day or (local.hour, local.minute) < (23, 50):
            return None
        return _iso(created)
    except (sqlite3.Error, DiaryError, TypeError, KeyError):
        return None


def status_day(profile: str | Path, session_id: str, day: str,
               *, now: datetime | str | None = None) -> dict[str, Any]:
    """Read a diary status without creating directories, tables, or files."""
    day = _day(day)
    profile_root, _, database = _trusted_binding(profile, session_id)
    instant = _instant(now, default_now=True)
    try:
        with closing(_safe_db(database, readonly=True)) as conn:
            if not _table_exists(conn):
                return {"status": "missing", "day": day}
            row = _read_row(conn, day)
            if row is None or row["session_id"] != session_id:
                return {"status": "missing", "day": day}
            if row["event_id"] != EVENT_PREFIX + day:
                return {"status": "unavailable", "day": day, "reason": "diary_event_binding_invalid"}
            result = _safe_summary(row)
            if row["state"] in {"collecting", "generating"}:
                try:
                    expiry = _instant(row["lease_until"]) if row["lease_until"] else None
                except DiaryError:
                    expiry = None
                if expiry is None:
                    return {"status": "failed", "day": day, "reason": "diary_lease_invalid"}
                if expiry <= instant:
                    reason = ("generation_outcome_unavailable"
                              if row["input_hash"] or int(row["generation_attempts"] or 0) > 0
                              else "diary_collection_interrupted")
                    return {"status": "failed", "day": day, "reason": reason}
                result["status"] = "running"
            if row["state"] in {"checkpoint", "completed"} and row["relative_path"]:
                expected = f"persona-runtime/diary/{day}.md"
                if row["relative_path"] != expected:
                    return {"status": "unavailable", "day": day, "reason": "diary_path_binding_invalid"}
                target = profile_root / expected
                result["file_state"] = "present" if target.is_file() and not target.is_symlink() else "missing"
            return result
    except (sqlite3.Error, OSError, DiaryError):
        return {"status": "unavailable", "day": day, "reason": "diary_status_unavailable"}


def _claim(profile: Path, session_id: str, database: Path, day: str,
           now: datetime) -> tuple[str, str | None, sqlite3.Row | None]:
    claim_id = secrets.token_hex(24)
    stamp = _iso(now)
    lease_until = _iso(now + timedelta(seconds=LEASE_SECONDS))
    with closing(_safe_db(database)) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = _read_row(conn, day) if _table_exists(conn) else None
            if row is not None:
                if row["session_id"] != session_id:
                    conn.execute("ROLLBACK")
                    raise DiaryError("diary_binding_conflict")
                if row["state"] == "completed":
                    conn.execute("COMMIT")
                    return "completed", None, row
                if row["state"] == "checkpoint" and row["checkpoint_path"]:
                    conn.execute(f"UPDATE {TABLE} SET state='checkpoint',claim_id=?,lease_until=?,updated_at=? WHERE local_date=?",
                                 (claim_id, lease_until, stamp, day))
                    conn.execute("COMMIT")
                    return "checkpoint", claim_id, _read_row(conn, day)
                if row["state"] in {"collecting", "generating"}:
                    expiry = _instant(row["lease_until"]) if row["lease_until"] else None
                    if expiry and expiry > now:
                        conn.execute("COMMIT")
                        return "in_progress", None, row
                    checkpoint = _checkpoint_payload(profile, day, session_id, row) if row["input_hash"] else None
                    if checkpoint is not None:
                        markdown, body_hash, words = _markdown(day, checkpoint["output"], checkpoint["bundle"])
                        checkpoint_rel = f"persona-runtime/diary/.{day}.checkpoint.json"
                        final_rel = f"persona-runtime/diary/{day}.md"
                        conn.execute(f"UPDATE {TABLE} SET state='checkpoint',claim_id=?,lease_until=?,checkpoint_path=?,body_sha256=?,word_count=?,relative_path=?,updated_at=? WHERE local_date=?",
                                     (claim_id, lease_until, checkpoint_rel, body_hash, words, final_rel, stamp, day))
                        conn.execute("COMMIT")
                        return "checkpoint", claim_id, _read_row(conn, day)
                    # A stale generation may have returned a model result that
                    # was not checkpointed. Do not call the model again when
                    # its outcome is unknowable; collection without an input
                    # hash is safe to resume because no generation began.
                    if row["input_hash"] or int(row["generation_attempts"] or 0) > 0:
                        conn.execute(f"UPDATE {TABLE} SET state='failed',failure_code='generation_outcome_unavailable',claim_id=NULL,lease_until=NULL,updated_at=? WHERE local_date=?",
                                     (stamp, day))
                        conn.execute("COMMIT")
                        return "failed", None, _read_row(conn, day)
                    conn.execute(f"UPDATE {TABLE} SET state='collecting',claim_id=?,lease_until=?,updated_at=? WHERE local_date=?",
                                 (claim_id, lease_until, stamp, day))
                    conn.execute("COMMIT")
                    return "collecting", claim_id, _read_row(conn, day)
                if row["state"] == "failed":
                    conn.execute("COMMIT")
                    return "failed", None, row
            today = now.astimezone(SHANGHAI).date().isoformat()
            if row is not None and row["cutoff_at"]:
                cutoff_at = row["cutoff_at"]
            else:
                cutoff_at = _started_fifo_cutoff(conn, profile, session_id, day)
                if cutoff_at is None:
                    conn.execute("COMMIT")
                    reason = "diary_fifo_event_unavailable" if day == today else "historical_diary_creation_refused"
                    raise DiaryError(reason)
                if day > today:
                    conn.execute("COMMIT")
                    raise DiaryError("future_diary_creation_refused")
            # Do not even create the diary schema until the exact original
            # owner-private FIFO event proves that this date was admitted.
            _ensure_table(conn)
            event_id = EVENT_PREFIX + day
            conn.execute(f"""INSERT INTO {TABLE}(
                local_date,event_id,session_id,state,claim_id,lease_until,cutoff_at,generation_attempts,created_at,updated_at)
                VALUES(?,?,?,'collecting',?,?,?,0,?,?)""",
                (day, event_id, session_id, claim_id, lease_until, cutoff_at, stamp, stamp))
            conn.execute("COMMIT")
            return "collecting", claim_id, _read_row(conn, day)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def _update_claim(database: Path, day: str, claim_id: str, fields: dict[str, Any]) -> sqlite3.Row:
    allowed = {"state", "claim_id", "lease_until", "input_hash", "checkpoint_sha256", "checkpoint_path",
               "body_sha256", "word_count", "relative_path", "failure_code", "generation_attempts"}
    if not fields or set(fields) - allowed:
        raise DiaryError("diary_update_invalid")
    values = dict(fields)
    values["updated_at"] = _iso(datetime.now(UTC))
    assignments = ",".join(f"{key}=?" for key in values)
    with closing(_safe_db(database)) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(f"UPDATE {TABLE} SET {assignments} WHERE local_date=? AND claim_id=?",
                                  [*values.values(), day, claim_id])
            if cursor.rowcount != 1:
                conn.execute("ROLLBACK")
                raise DiaryError("diary_claim_lost")
            conn.execute("COMMIT")
            row = _read_row(conn, day)
            if row is None:
                raise DiaryError("diary_row_missing")
            return row
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def _fail_claim(database: Path, day: str, claim_id: str, code: str) -> dict[str, Any]:
    safe = code if re.fullmatch(r"[a-z0-9_]{1,80}", code or "") else "diary_failed"
    try:
        row = _update_claim(database, day, claim_id,
                            {"state": "failed", "failure_code": safe, "lease_until": None, "claim_id": None})
        return _safe_summary(row)
    except DiaryError:
        return {"status": "failed", "day": day, "failure": safe}


def _complete_from_checkpoint(profile: Path, database: Path, day: str, claim_id: str,
                              row: sqlite3.Row) -> dict[str, Any]:
    try:
        checkpoint = _checkpoint_payload(profile, day, row["session_id"], row)
        if checkpoint is None:
            raise DiaryError("checkpoint_integrity_failed")
        content, body_hash, words = _markdown(day, checkpoint["output"], checkpoint["bundle"])
        if body_hash != row["body_sha256"] or words != row["word_count"]:
            raise DiaryError("checkpoint_integrity_failed")
        directory = _diary_dir(profile, create=True)
        path = directory / f"{day}.md"
        _atomic_create(path, content, body_hash)
        relative = str(path.relative_to(profile)).replace("\\", "/")
        completed = _update_claim(database, day, claim_id,
                                  {"state": "completed", "lease_until": None, "claim_id": None,
                                   "relative_path": relative, "failure_code": None})
        try:
            _checkpoint_path(profile, day, create=False).unlink()
        except OSError:
            pass
        summary = _safe_summary(completed)
        return {key: summary[key] for key in ("status", "day", "word_count", "relative_path", "body_sha256")}
    except DiaryError as exc:
        if str(exc) in {"diary_atomic_write_failed", "diary_existing_file_conflict", "diary_path_unsafe",
                        "diary_path_missing", "diary_file_unsafe", "checkpoint_persist_failed"}:
            return {"status": "pending", "day": day, "reason": str(exc)}
        return _fail_claim(database, day, claim_id, str(exc))
    except Exception:
        # Keep the durable private checkpoint and its claim state. The next
        # retry can finish the file/receipt without calling the model again.
        return {"status": "pending", "day": day, "reason": "checkpoint_recovery_failed"}


def _completed_readback(profile: Path, database: Path, day: str, row: sqlite3.Row) -> dict[str, Any]:
    try:
        directory = _diary_dir(profile, create=False)
        path = directory / f"{day}.md"
        if row["relative_path"] != str(path.relative_to(profile)).replace("\\", "/"):
            return {"status": "failed", "day": day, "reason": "completed_path_mismatch"}
        if (not path.exists() or path.is_symlink()
                or hashlib.sha256(path.read_bytes()).hexdigest() != row["body_sha256"]):
            return {"status": "failed", "day": day, "reason": "completed_file_integrity_failed"}
        return _safe_summary(row)
    except (DiaryError, OSError, ValueError, TypeError):
        return {"status": "failed", "day": day, "reason": "completed_readback_failed"}


def run_day(profile: str | Path, session_id: str, day: str,
            *, now: datetime | str | None = None,
            generator: Callable[[dict[str, Any]], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Generate once, checkpoint the validated output, then atomically save it."""
    day = _day(day)
    profile_root, bound_session, database = _trusted_binding(profile, session_id)
    instant = _instant(now, default_now=True)
    try:
        state, claim_id, row = _claim(profile_root, bound_session, database, day, instant)
    except DiaryError as exc:
        return {"status": "failed", "day": day, "reason": str(exc)}
    if state == "completed" and row is not None:
        completed = _completed_readback(profile_root, database, day, row)
        if completed.get("status") != "completed":
            return completed
        return {key: completed[key] for key in ("status", "day", "word_count", "relative_path", "body_sha256")}
    if state == "in_progress":
        return {"status": "running", "day": day}
    if state == "failed":
        return _safe_summary(row) if row is not None else {"status": "failed", "day": day}
    if state == "checkpoint" and claim_id and row is not None:
        return _complete_from_checkpoint(profile_root, database, day, claim_id, row)
    if state != "collecting" or not claim_id:
        return {"status": "failed", "day": day, "reason": "diary_claim_invalid"}
    try:
        # For a resumed prior-day FIFO event, the first owner enqueue time is
        # the immutable evidence cutoff. Never widen the historical bundle to
        # the next day's resume time.
        cutoff = _instant(row["cutoff_at"]) if row is not None and row["cutoff_at"] else instant
        bundle = build_bundle(profile_root, bound_session, day, now=cutoff)
        input_json = json.dumps(bundle, ensure_ascii=False, separators=(",", ":"))
        input_hash = hashlib.sha256(input_json.encode("utf-8")).hexdigest()
        row = _update_claim(database, day, claim_id,
                            {"state": "generating", "input_hash": input_hash,
                             "lease_until": _iso(instant + timedelta(seconds=LEASE_SECONDS)),
                             "generation_attempts": int(row["generation_attempts"] or 0) + 1})
        model = _validated_model()
        if generator is None:
            expected_profile = Path(importlib.import_module("bridge").PROFILE_ROOT).resolve(strict=True)
            if profile_root != expected_profile:
                return _fail_claim(database, day, claim_id, "fixture_generator_required")
            generate = model.generate
        elif callable(generator):
            generate = generator
        else:
            return _fail_claim(database, day, claim_id, "generator_invalid")
        value = generate(bundle)
        validated = model.validate_output(value, bundle)
        markdown, body_hash, words = _markdown(day, validated, bundle)
        checkpoint = {"schema": "nai-diary-checkpoint-v1", "day": day,
                      "session_id": bound_session, "input_hash": input_hash,
                      "bundle": bundle, "output": validated}
        checkpoint_bytes = json.dumps(checkpoint, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        checkpoint_hash = hashlib.sha256(checkpoint_bytes).hexdigest()
        checkpoint_path = _checkpoint_path(profile_root, day, create=True)
        _atomic_create(checkpoint_path, checkpoint_bytes.decode("utf-8"), checkpoint_hash)
        row = _update_claim(database, day, claim_id,
                            {"state": "checkpoint", "checkpoint_sha256": checkpoint_hash,
                             "checkpoint_path": f"persona-runtime/diary/.{day}.checkpoint.json",
                             "body_sha256": body_hash, "word_count": words,
                             "relative_path": f"persona-runtime/diary/{day}.md",
                             "lease_until": _iso(instant + timedelta(seconds=LEASE_SECONDS))})
        return _complete_from_checkpoint(profile_root, database, day, claim_id, row)
    except DiaryError as exc:
        return _fail_claim(database, day, claim_id, str(exc))
    except Exception as exc:
        # Only stable exception type/code reaches the local ledger/CLI.
        code = getattr(exc, "code", None)
        if not isinstance(code, str):
            code = "diary_generation_failed"
        return _fail_claim(database, day, claim_id, code)


def _cli() -> int:
    parser = argparse.ArgumentParser(description="Owner-only local diary helper")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "status"):
        command = sub.add_parser(name)
        command.add_argument("--root", required=True)
        command.add_argument("--session-id", required=True)
        command.add_argument("--day", required=True)
    args = parser.parse_args()
    try:
        if args.command == "status":
            result = status_day(args.root, args.session_id, args.day)
        else:
            result = run_day(args.root, args.session_id, args.day)
    except DiaryError as exc:
        result = {"status": "refused", "day": args.day if DAY_RE.fullmatch(args.day or "") else None,
                  "reason": str(exc)}
    except Exception:
        result = {"status": "failed", "day": args.day if DAY_RE.fullmatch(args.day or "") else None,
                  "reason": "diary_unavailable"}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result.get("status") in {"completed", "missing", "running", "pending"} else 1


if __name__ == "__main__":
    raise SystemExit(_cli())
