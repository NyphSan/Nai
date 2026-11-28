#!/usr/bin/env python3
"""Fixed-route companion MCP: reuse read-only context and accept one source ID for writeback."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

sys.dont_write_bytecode = True

PROJECT_ROOT = Path("C:/dev/Nai").resolve()
ARTIFACT_ROOT = PROJECT_ROOT / "outputs/2026-10-27-gpt-companion-roadmap/recovery-integration/writeback"
EXPECTED_SCRIPT = ARTIFACT_ROOT / "companion_actions_mcp.py"
BASE_PATH = PROJECT_ROOT / "outputs/2026-10-27-gpt-companion-roadmap/recovery-integration/memory-bridge/companion_context_mcp.py"
PROFILE_ROOT = PROJECT_ROOT / "outputs/2026-10-27-gpt-companion-roadmap/runtime-data"
TULPA_ROOT = Path("E:/Project/VTuber/Tulpa/Tulpa")
ACCESS_DB = TULPA_ROOT / "data/mcp-access.sqlite3"
GUARD_PATH = PROJECT_ROOT / "outputs/2026-10-27-gpt-companion-roadmap/recovery-integration/startup/Get-MasterCompanionState.py"
CONNECTION_ID = "6837cab3ac0c413da0080d1d61eead1d"
TARGET = "1000000001:direct:1000000000"
PERSONA = "wakaba_mutsumi"
THREAD_ID = "d3d12778-982b-54a0-87e8-42c0ee60fdd8"
MASTER_QQ = "1000000000"
BOT_QQ = "1000000001"
MAX_REQUEST_BYTES = 16384
MAX_REPLY_CHARS = 2800
STATE_NAME = "master-message-writeback.json"
STAGE_DIRNAME = "staging"
PAUSE_COMMANDS = {"先忙", "我先忙了", "别主动", "暂停主动", "安静一下"}
RESUME_COMMANDS = {"恢复主动", "可以主动了", "继续主动"}
SIGNED_INTEGER = re.compile(r"-?(?:0|[1-9][0-9]{0,18})\Z")
# Reject explicit credential-label/value expressions, including natural English
# copulas and Chinese equivalents. The label must be followed by a value; mere
# discussion of passwords, secrets, or security is not enough to block memory.
SENSITIVE = re.compile(
    r"(?:"
    r"\b(?:(?:my|our|the|account|login|sign[- ]?in|email|wifi|wi[- ]?fi|bank|api)\s+)*(?:"
    r"password|passphrase|passcode|pin|otp|verification\s+code|one[- ]time\s+(?:code|password)|"
    r"secret|api[_ -]?key|access[_ -]?key|access[_ -]?token|private\s+key|security\s+code)"
    r"(?:\s+(?:for|of)\s+(?:my|our|the)\s+(?:account|login|email|wifi|wi[- ]?fi|bank))?"
    r"\s*(?:is|equals?|=|:|：)\s*['\"“”‘’]?"
    r"(?!(?:not|never|wrong|incorrect|missing|expired|forgot(?:ten)?|reset|changed|updated|working|"
    r"strong|weak|secure|invalid|unavailable|a|an|the)\b)\S+"
    r"|\b(?:i|we)\s+(?:set|changed|updated|reset|use|chose|choose)\s+(?:(?:my|our|the)\s+)?"
    r"(?:password|passphrase|passcode|pin|otp|verification\s+code|secret|api[_ -]?key|access[_ -]?token|private\s+key)"
    r"\s+(?:to|as|equal\s+to)\s*['\"“”‘’]?"
    r"(?!(?:not|never|wrong|incorrect|missing|expired|forgot(?:ten)?|reset|changed|updated|working|"
    r"strong|weak|secure|invalid|unavailable|a|an|the)\b)\S+"
    r"|(?:(?:我的|我们(?:的)?|账户(?:的)?|登录(?:的)?|电子邮件(?:的)?|wifi(?:的)?|银行卡(?:的)?)\s*)?"
    r"(?:登录)?(?:密码|口令|通行码|验证码|动态码|密钥|访问令牌|令牌|私钥|秘密)"
    r"\s*(?:是|为|等于|叫|设为|设置为|[:：=])\s*['\"“”‘’]?"
    r"(?!(?:不|错的?|错误的?|无效|过期|忘记|忘了|重置|更改|更换|不可用|正常|安全|强|弱|一个|一条)(?:$|\s|[，。！？,.;!?]))\S+"
    r"|(?:我)?(?:把|将)(?:我的)?(?:登录)?(?:密码|口令|通行码|验证码|动态码|密钥|访问令牌|令牌|私钥|秘密)"
    r"\s*(?:设为|设置为|改为|设成|换成)\s*['\"“”‘’]?"
    r"(?!(?:不|错的?|错误的?|无效|过期|忘记|忘了|重置|更改|更换|不可用|正常|安全|强|弱|一个|一条)(?:$|\s|[，。！？,.;!?]))\S+"
    r"|\b(?:sk|rk|ghp|gho|github_pat|AKIA)[-_][A-Za-z0-9_-]{12,}\b"
    r"|\bbearer\s+[A-Za-z0-9._~+/-]{12,}"
    r"|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"
    r")", re.I,
)


class ActionError(Exception):
    pass


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ActionError("dependency unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _modules() -> tuple[Any, Any, Any, Any, Any]:
    return (
        _load("_actions_context_base", BASE_PATH),
        _load("_actions_journal", PROJECT_ROOT / "tools/companion-runtime/companion_journal.py"),
        _load("_actions_private_memory", PROJECT_ROOT / "tools/companion-runtime/companion_private_memory.py"),
        _load("_actions_style_feedback", PROJECT_ROOT / "tools/companion-runtime/companion_style_feedback.py"),
        _load("_actions_runtime", PROJECT_ROOT / "tools/companion-runtime/companion_runtime.py"),
    )


def _guard() -> dict[str, Any]:
    expected_exe = TULPA_ROOT / "runtime/python.exe"
    completed = subprocess.run(
        [str(expected_exe), "-X", "utf8", "-B", str(GUARD_PATH), "--connection", CONNECTION_ID, "--target", TARGET],
        cwd=str(TULPA_ROOT), capture_output=True, text=True, encoding="utf-8", timeout=8, check=False,
    )
    try:
        result = json.loads(completed.stdout)
    except Exception as exc:
        raise ActionError("guard unknown") from exc
    if (completed.returncode != 0 or not isinstance(result, dict)
            or result.get("status") != "active" or result.get("connection") != CONNECTION_ID
            or result.get("target") != TARGET or result.get("connectionEnabled") is not True
            or result.get("sessionActive") is not True):
        raise ActionError("guard refused")
    return result


def _open_db(path: Path) -> sqlite3.Connection:
    resolved = path.resolve(strict=True)
    if resolved != ACCESS_DB.resolve(strict=True):
        raise ActionError("source path rejected")
    db = sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def _latest_master_id(db: sqlite3.Connection, session_id: str) -> int | None:
    row = db.execute(
        "SELECT MAX(id) AS last_id FROM chat_inbox WHERE session_id=? AND json_valid(payload) "
        "AND CASE WHEN json_valid(payload) THEN json_type(payload,'$.sender_id') END='text' "
        "AND CASE WHEN json_valid(payload) THEN json_extract(payload,'$.sender_id') END=? "
        "AND CASE WHEN json_valid(payload) THEN json_extract(payload,'$.source') END='onebot_websocket' "
        "AND CASE WHEN json_valid(payload) THEN json_extract(payload,'$.is_self') END=0",
        (session_id, MASTER_QQ),
    ).fetchone()
    value = row["last_id"] if row else None
    return value if type(value) is int else None


def _validated_source(event_id: int, db_path: Path = ACCESS_DB) -> dict[str, Any]:
    if type(event_id) is not int or event_id <= 0 or event_id >= 2**63:
        raise ActionError("event id invalid")
    db = _open_db(db_path)
    try:
        sessions = db.execute(
            "SELECT id,grant_id,conversation_id,persona_preset,active FROM chat_sessions "
            "WHERE grant_id=? AND conversation_id=? AND persona_preset=? AND active=1",
            (CONNECTION_ID, TARGET, PERSONA),
        ).fetchall()
        if len(sessions) != 1:
            raise ActionError("session refused")
        session = sessions[0]
        if (session["grant_id"] != CONNECTION_ID or session["conversation_id"] != TARGET
                or session["persona_preset"] != PERSONA or session["active"] != 1):
            raise ActionError("session refused")
        rows = db.execute(
            "SELECT id,session_id,message_id,payload,delivered FROM chat_inbox WHERE session_id=? AND id=?",
            (session["id"], event_id),
        ).fetchall()
        if len(rows) != 1:
            raise ActionError("source row unavailable")
        row = rows[0]
        if row["delivered"] != 1:
            raise ActionError("source not delivered")
        if not isinstance(row["payload"], str) or len(row["payload"].encode("utf-8")) > 20000:
            raise ActionError("source invalid")
        payload = json.loads(row["payload"])
        if not isinstance(payload, dict):
            raise ActionError("source invalid")
        message_id = row["message_id"]
        if (not isinstance(message_id, str) or not SIGNED_INTEGER.fullmatch(message_id)
                or int(message_id) == 0 or abs(int(message_id)) >= 2**63):
            raise ActionError("message id invalid")
        required = {
            "source": "onebot_websocket", "onebot_message_id": message_id,
            "conversation_id": TARGET, "sender_id": MASTER_QQ,
            "is_self": False, "synthetic": False, "truncated": False,
        }
        if any(type(payload.get(key)) is not type(expected) or payload.get(key) != expected
               for key, expected in required.items()):
            raise ActionError("source identity refused")
        recalled = payload.get("recalled", False)
        timestamp_ms = payload.get("timestamp")
        content = payload.get("content")
        segments = payload.get("segments")
        if (type(recalled) is not bool or recalled is not False or type(timestamp_ms) is not int
                or timestamp_ms <= 0 or not isinstance(content, str)
                or not content.strip() or len(content) > 1200 or not isinstance(segments, list)):
            raise ActionError("source content refused")
        # mcp_chat.receive stores OneBot seconds as integer milliseconds.
        timestamp = timestamp_ms // 1000
        if timestamp <= 0:
            raise ActionError("source timestamp invalid")
        if (any(not isinstance(seg, dict) or seg.get("type") != "text" or not isinstance(seg.get("text"), str)
                for seg in segments) or "".join(seg["text"] for seg in segments) != content):
            raise ActionError("non-text source refused")
        return {
            "event_id": event_id, "session_id": session["id"], "message_id": message_id,
            # These values identify the authorized Codex owner scope. The
            # archive session id above belongs to Tulpa's chat_sessions table
            # and is a separate identifier domain.
            "owner_thread_id": THREAD_ID, "grant_id": session["grant_id"],
            "target": session["conversation_id"], "persona_preset": session["persona_preset"],
            "timestamp": timestamp, "timestamp_ms": timestamp_ms, "content": content,
            "latest_master": _latest_master_id(db, session["id"]) == event_id,
        }
    except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        raise ActionError("source unavailable") from exc
    finally:
        db.close()


def _parse(text: str, style: Any) -> dict[str, Any]:
    value = text.strip()
    if value in PAUSE_COMMANDS:
        return {"type": "pause"}
    if value in RESUME_COMMANDS:
        return {"type": "resume"}
    if re.fullmatch(r"(?:停止私聊|停止私聊接话|关闭私聊接话)", value):
        return {"type": "unsupported", "status": "refused", "reply": "当前写回入口不支持停止私聊接话。"}
    if value.endswith(("?", "？")):
        return {"type": "ordinary"}
    if re.match(r"^(?:请)?(?:不要记住|别记住|不用记住|请别记住|你(?:还)?记住|你记得|他说记住)", value):
        return {"type": "ordinary"}
    # Accept a small, explicit polite prefix without broadening ordinary
    # conversational text into implicit memory requests.
    request_text = re.sub(r"^请(?=(?:记住|帮我记一下|这件事记一下))", "", value)
    if re.match(r"^(?:记住[：:,，]?|帮我记一下[：:,，]?)\s*(?:他说|她说|原话是|有人说|引用)", request_text):
        return {"type": "ordinary"}
    correction = re.fullmatch(r"更正记忆[：:,，]\s*(.+?)\s*(?:->|→|改为)\s*(.+)", value)
    if correction:
        old, content = correction.group(1).strip(), correction.group(2).strip()
        return {"type": "correction", "old": old, "content": content} if old and content else {
            "type": "clarify", "reply": "更正内容不完整，请按“更正记忆：原句 → 新内容”发来。"}
    if re.fullmatch(r"(?:记住(?:这个)?|帮我记一下|这件事记一下)[：:,，。！!？?]*", request_text):
        return {"type": "clarify", "reply": "想记哪一句？把具体内容发来，我再按原意保存。"}
    match = re.fullmatch(r"(?:记住[：:,，]|帮我记一下[：:,，]?|这件事记一下[：:,，]?)\s*(.+)", request_text)
    if match:
        content = match.group(1).strip()
        return {"type": "save", "content": content} if content else {
            "type": "clarify", "reply": "想记哪一句？把具体内容发来，我再按原意保存。"}
    # A direct declarative "记住我/我们/你/以后/下次..." is also an
    # explicit request. Keep the anchor word in the stored source sentence.
    match = re.fullmatch(r"记住((?:我|我们|你|以后|下次)\s*.+)", request_text)
    if match:
        content = match.group(1).strip()
        if re.search(r"(?:什么|谁|为何|为什么|怎么|是否|是不是|哪(?:个|些|里|儿)?)$", content):
            return {"type": "ordinary"}
        return {"type": "save", "content": content}
    category = style._style_category(value)
    if category is not None:
        return {"type": "style", "content": value, "style_category": category}
    return {"type": "ordinary"}


def _kind(content: str, style: Any) -> tuple[str, str | None]:
    category = style._style_category(content)
    if category:
        return "preference", category
    if re.search(r"我(?:很)?(?:喜欢|不喜欢|更喜欢|偏好)", content):
        return "preference", None
    if re.search(r"我对.{1,80}(?:感兴趣|有兴趣)|我(?:一直)?关注", content):
        return "interest", None
    return "shared_experience", None


def _summary(kind: str, content: str) -> str:
    prefix = {"preference": "master明确表达偏好：", "interest": "master明确表达兴趣：",
              "shared_experience": "master明确告诉我："}[kind]
    return prefix + content


def _source_ref(source: dict[str, Any]) -> tuple[str, str]:
    occurred = datetime.fromtimestamp(source["timestamp"], timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    ref = f"qq-message-id:{source['message_id']};occurred_at:{occurred};scope:thread:{THREAD_ID}"
    identity = json.dumps([MASTER_QQ, THREAD_ID, source["message_id"]], separators=(",", ":"))
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
    return ref, digest


def _safe_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if path.is_symlink():
        raise ActionError("state path refused")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception as exc:
        raise ActionError("state unavailable") from exc
    if not isinstance(value, dict):
        raise ActionError("state invalid")
    return value


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    if path.is_symlink():
        raise ActionError("state path refused")
    temporary = path.with_name(path.name + ".tmp")
    if temporary.is_symlink():
        raise ActionError("state path refused")
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    temporary.write_text(data, encoding="utf-8", newline="\n")
    temporary.replace(path)


def _fixture_or_production_profile(profile_root: Path, notes_root_for_tests: Path | None) -> bool:
    base = profile_root.resolve(strict=True)
    if base == PROFILE_ROOT.resolve(strict=False):
        if notes_root_for_tests is not None:
            raise ActionError("test root rejected")
        return False
    marker = base / ".companion-test-profile"
    if not marker.is_file() or notes_root_for_tests is None:
        raise ActionError("non-production profile rejected")
    return True


def _effect_receipt(event_id: int, record_id: str | None, effect_state: str,
                    *, status: str | None = None) -> dict[str, Any]:
    if status is None:
        status = {
            "committed_readback_unverified": "committed",
            "readback_confirmed": "saved",
            "readback_superseded": "already_superseded",
            "commit_unknown": "unknown",
            "control_confirmed": "control_confirmed",
            "control_unknown": "unknown",
        }[effect_state]
    result: dict[str, Any] = {
        "status": status, "source_event_id": event_id, "effect_state": effect_state,
    }
    if record_id is not None:
        result["record_id"] = record_id
    return result


def _present_effect_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    result = dict(receipt)
    state = receipt.get("effect_state")
    replies = {
        "committed_readback_unverified": "记录已提交，但读回尚未确认。",
        "readback_confirmed": "记忆已提交并读回核对。",
        "readback_superseded": "这条记录已提交并核对，但后续已有更新；没有恢复旧记录。",
        "commit_unknown": "发布结果无法确认，我不会说已经记住，也不会自动重复发布。",
        "control_confirmed": "主动联系设置已生效。",
        "control_unknown": "控制操作结果未知，为避免重复执行，请核对当前状态。",
    }
    result["reply"] = replies.get(state, "操作效果已记录。")
    return result


def _persist_effect_receipt(state_path: Path, state: dict[str, Any], entry: dict[str, Any],
                            receipt: dict[str, Any]) -> None:
    # This is bounded truth recording for an operation whose effect is already
    # confirmed (or genuinely unknown); a post-effect guard cannot erase it.
    entry["receipt"] = receipt
    entry["phase"] = receipt["effect_state"]
    _atomic_json(state_path, state)


def _require_active(auth: Callable[[], dict[str, Any]]) -> None:
    result = auth()
    if not isinstance(result, dict) or result.get("status") != "active":
        raise ActionError("guard refused")


def _process(event_id: int, *, profile_root: Path = PROFILE_ROOT,
             source_provider: Callable[[int], dict[str, Any]] | None = None,
             latest_provider: Callable[[int], bool] | None = None,
             guard: Callable[[], dict[str, Any]] | None = None,
             notes_root_for_tests: Path | None = None,
             action_callback: Callable[[Path, str], Any] | None = None,
             readback_callback: Callable[..., dict[str, Any]] | None = None,
             publisher_callback: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    if type(event_id) is not int or event_id <= 0 or event_id >= 2**63:
        return {"status": "refused", "reply": "消息来源编号无效。"}
    effect_receipt: dict[str, Any] | None = None
    try:
        fixture = _fixture_or_production_profile(profile_root, notes_root_for_tests)
        base, journal, memory, style, runtime = _modules()
        profile = base._validate_profile(profile_root)
        auth = guard or _guard
        # A replay is a new invocation: permission and the archived source must
        # be checked before even a durable historical receipt can be reused.
        _require_active(auth)
        event_key = str(event_id)
        state_path = profile_root / STATE_NAME
        state = _safe_json(state_path, {"schema": "master-message-writeback-v1", "events": {}})
        if state.get("schema") != "master-message-writeback-v1" or not isinstance(state.get("events"), dict):
            raise ActionError("state invalid")
        entry = state["events"].get(event_key)
        source = source_provider(event_id) if source_provider else _validated_source(event_id)
        if (not isinstance(source, dict)
                or not isinstance(source.get("session_id"), str) or not source["session_id"]
                or source.get("owner_thread_id") != THREAD_ID
                or source.get("grant_id") != CONNECTION_ID
                or source.get("target") != TARGET
                or source.get("persona_preset") != PERSONA
                or not isinstance(source.get("content"), str) or not isinstance(source.get("message_id"), str)):
            raise ActionError("source refused")
        source_sha256 = hashlib.sha256(source["content"].encode("utf-8")).hexdigest()
        _require_active(auth)
        request = _parse(source.get("content", ""), style)
        if entry is not None:
            if (not isinstance(entry, dict) or entry.get("message_id") != source.get("message_id")
                    or entry.get("source_sha256") != source_sha256):
                return {"status": "refused", "reply": "该消息编号与既有计划冲突，未继续处理。"}
            receipt = entry.get("receipt")
            if isinstance(receipt, dict):
                return _present_effect_receipt(receipt) if receipt.get("effect_state") else dict(receipt)
            if entry.get("type") in {"pause", "resume"}:
                return {"status": "unknown", "reply": "控制操作结果未知；为避免重复执行，请核对当前状态。"}
        if request["type"] == "ordinary":
            return {"status": "ignored", "reply": "这条消息没有明确的记忆请求或未来交流反馈。"}
        if request["type"] == "unsupported":
            return {"status": "refused", "reply": request["reply"]}
        if request["type"] == "clarify":
            return {"status": "clarify", "reply": request["reply"]}
        if request["type"] in {"pause", "resume"}:
            latest = latest_provider(event_id) if latest_provider else source.get("latest_master") is True
            if not latest:
                return {"status": "ignored", "reply": "这条控制消息已过期，当前状态未改变。"}
            plan = {"type": request["type"], "message_id": source["message_id"],
                    "source_sha256": source_sha256, "phase": "preparation"}
            state["events"][event_key] = plan
            _require_active(auth)
            _atomic_json(state_path, state)
            _require_active(auth)
            still_latest = latest_provider(event_id) if latest_provider else _validated_source(event_id).get("latest_master") is True
            if not still_latest:
                plan["receipt"] = {"status": "ignored", "reply": "控制消息已过期，当前状态未改变。"}
                plan["phase"] = "complete"
                _require_active(auth)
                _atomic_json(state_path, state)
                return dict(plan["receipt"])
            try:
                if action_callback:
                    action_callback(profile_root, request["type"])
                else:
                    _run_control(profile_root, request["type"])
            except Exception:
                effect_receipt = _effect_receipt(event_id, None, "control_unknown")
                _persist_effect_receipt(state_path, state, plan, effect_receipt)
                return _present_effect_receipt(effect_receipt)
            effect_receipt = _effect_receipt(event_id, None, "control_confirmed",
                status=request["type"] + "d")
            _persist_effect_receipt(state_path, state, plan, effect_receipt)
            return _present_effect_receipt(effect_receipt)
        content = request.get("content", "")
        if not isinstance(content, str) or not content.strip() or len(content) > 500:
            return {"status": "refused", "reply": "内容为空或超过记忆长度限制，没有写入。"}
        if SENSITIVE.search(content):
            return {"status": "refused", "reply": "这像是凭据或秘密信息，我不会写入长期记忆。"}
        source_ref, digest = _source_ref(source)
        record_id = "qq-message-" + digest
        note_name = datetime.fromtimestamp(source["timestamp"], timezone.utc).strftime("%Y%m%d-%H%M") + f"-ruoye-qq-memory-{digest}.md"
        stage_name = f"master-message-{digest}.json"
        if entry is not None:
            plan = entry.get("plan")
            if (not isinstance(plan, dict) or plan.get("record", {}).get("id") != record_id
                    or plan.get("source_ref") != source_ref or plan.get("note_name") != note_name):
                return {"status": "refused", "reply": "持久写入计划与原消息不一致，未继续写入。"}
            record = plan["record"]
            summary = record["summary"]
        else:
            content_request = request.get("content", "")
            correction = request["type"] == "correction"
            if correction:
                resolved = memory.resolve_correction(profile_root, THREAD_ID, request["old"],
                    allowed_root=notes_root_for_tests)
                if resolved.get("status") != "unique":
                    return {"status": "refused", "reply": "没有找到唯一且可更正的原记忆，未改变任何记录。"}
                prior_id = resolved["id"]
                kind, category = _kind(content_request, style)
                if resolved["kind"] in {"preference", "interest"} and kind != resolved["kind"]:
                    return {"status": "refused", "reply": "更正内容会改变原记忆类别，未写入。"}
                kind = resolved["kind"] if resolved["kind"] in {"preference", "interest"} else kind
                style_tags = [tag for tag in resolved.get("tags", []) if isinstance(tag, str) and tag.startswith("assistant-style:")]
                supersedes = [prior_id]
            else:
                kind, category = _kind(content_request, style)
                style_tags, supersedes = [], []
            summary = _summary(kind, content_request)
            if len(summary) > 500:
                return {"status": "refused", "reply": "添加来源说明后会超过记忆长度限制，请缩短后重发。"}
            record = {
                "id": record_id, "scope": f"thread:{THREAD_ID}", "kind": kind, "status": "active",
                "summary": summary, "occurred_at": datetime.fromtimestamp(source["timestamp"], timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                "source_refs": [source_ref],
                "tags": sorted(set(style_tags + ([f"assistant-style:{category}"] if category else []))),
                "importance": 0.8 if kind == "preference" else 0.6, "supersedes": supersedes,
            }
            plan = {"record": record, "source_ref": source_ref, "note_name": note_name,
                    "input_name": stage_name, "request_type": request["type"]}
            entry = {"type": request["type"], "message_id": source["message_id"],
                     "source_sha256": source_sha256, "phase": "preparation", "plan": plan}
            state["events"][event_key] = entry
            _require_active(auth)
            _atomic_json(state_path, state)
        existing = memory.lookup_record(profile_root, THREAD_ID, record_id, source_ref,
                                         allowed_root=notes_root_for_tests)
        if existing.get("status") in {"found", "superseded"}:
            if existing.get("summary") != summary or existing.get("kind") != record["kind"]:
                return {"status": "refused", "reply": "已存在同源但内容不一致的记录，未覆盖。"}
            if existing.get("status") == "superseded":
                status, phase = "already_superseded", "readback_superseded"
            else:
                status, phase = ("corrected" if record.get("supersedes") else "saved"), "readback_confirmed"
            effect_receipt = _effect_receipt(event_id, record_id, phase, status=status)
            _persist_effect_receipt(state_path, state, entry, effect_receipt)
            return _present_effect_receipt(effect_receipt)
        if existing.get("status") not in {"not_found"}:
            return {"status": "unknown", "reply": "暂时无法确认这条记忆的写入状态，我不会声称已经记住。"}
        stage_dir = profile_root / STAGE_DIRNAME
        if stage_dir.is_symlink():
            raise ActionError("stage path refused")
        _require_active(auth)
        stage_dir.mkdir(exist_ok=True)
        stage_path = stage_dir / stage_name
        stage_payload = {"schema": "companion-memory-update-v1", "records": [record]}
        stage_text = json.dumps(stage_payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        if stage_path.exists():
            if stage_path.is_symlink() or stage_path.read_text(encoding="utf-8") != stage_text:
                return {"status": "refused", "reply": "暂存记录与原计划不一致，未写入。"}
        else:
            _require_active(auth)
            stage_path.write_text(stage_text, encoding="utf-8", newline="\n")
        _require_active(auth)
        try:
            if publisher_callback:
                published = publisher_callback(journal, profile_root, THREAD_ID,
                    f"staging/{stage_name}", note_name, notes_root_for_tests)
            else:
                published = journal._publish(profile_root, THREAD_ID, f"staging/{stage_name}", note_name,
                                             notes_root_for_tests=notes_root_for_tests)
        except Exception:
            effect_receipt = _effect_receipt(event_id, record_id, "commit_unknown")
            _persist_effect_receipt(state_path, state, entry, effect_receipt)
            return _present_effect_receipt(effect_receipt)
        if published.get("status") not in {"published", "adopted"} or published.get("bound") is not True:
            effect_receipt = _effect_receipt(event_id, record_id, "commit_unknown")
            _persist_effect_receipt(state_path, state, entry, effect_receipt)
            return _present_effect_receipt(effect_receipt)

        # The journal has confirmed an irreversible bound publication. Persist
        # this minimal truth receipt before any further guard or readback step.
        effect_receipt = _effect_receipt(event_id, record_id, "committed_readback_unverified")
        _persist_effect_receipt(state_path, state, entry, effect_receipt)
        try:
            _require_active(auth)
        except Exception:
            return _present_effect_receipt(effect_receipt)
        try:
            if readback_callback:
                verified = readback_callback(memory, profile_root, THREAD_ID, record_id, summary,
                    source_ref, record["supersedes"][0] if record["supersedes"] else None,
                    notes_root_for_tests)
            else:
                verified = memory.verify_record(profile_root, THREAD_ID, record_id, summary, source_ref,
                    (record["supersedes"][0] if record["supersedes"] else None), allowed_root=notes_root_for_tests)
            if verified.get("status") == "read_back":
                effect_receipt = _effect_receipt(event_id, record_id, "readback_confirmed",
                    status="corrected" if record["supersedes"] else "saved")
            else:
                # A later record may already supersede this one; verify that exact
                # source/record without resolving or publishing it again.
                _require_active(auth)
                verified = memory.lookup_record(profile_root, THREAD_ID, record_id, source_ref,
                                                 allowed_root=notes_root_for_tests)
                if (verified.get("status") in {"found", "superseded"}
                        and verified.get("summary") == summary and verified.get("kind") == record["kind"]):
                    if verified.get("status") == "superseded":
                        effect_receipt = _effect_receipt(event_id, record_id, "readback_superseded")
                    else:
                        effect_receipt = _effect_receipt(event_id, record_id, "readback_confirmed",
                            status="corrected" if record["supersedes"] else "saved")
                else:
                    return _present_effect_receipt(effect_receipt)
        except Exception:
            return _present_effect_receipt(effect_receipt)
        _persist_effect_receipt(state_path, state, entry, effect_receipt)
        if stage_path.exists():
            try:
                _require_active(auth)
                stage_path.unlink()
            except Exception:
                pass
        return _present_effect_receipt(effect_receipt)
    except ActionError as exc:
        if effect_receipt is not None:
            return _present_effect_receipt(effect_receipt)
        return {"status": "refused", "reply": "来源或当前授权无法核实，本次未继续处理；这不代表此前没有写回。", "reason": str(exc)}
    except Exception:
        if effect_receipt is not None:
            return _present_effect_receipt(effect_receipt)
        return {"status": "unknown", "reply": "处理结果无法确认，我不会声称已经记住。"}


def _run_control(profile_root: Path, command: str) -> None:
    python = TULPA_ROOT / "runtime/python.exe"
    runtime_script = PROJECT_ROOT / "tools/companion-runtime/companion_runtime.py"
    result = subprocess.run(
        [str(python), "-X", "utf8", "-B", str(runtime_script), "--root", str(profile_root), command,
         "--session-id", THREAD_ID], cwd=str(PROJECT_ROOT), capture_output=True, text=True,
        encoding="utf-8", timeout=8, check=False,
    )
    if result.returncode != 0:
        raise ActionError("control action unknown")
    try:
        data = json.loads(result.stdout)
    except Exception as exc:
        raise ActionError("control action unknown") from exc
    if not isinstance(data, dict) or data.get("paused") is not (command == "pause"):
        raise ActionError("control action unknown")


def _tool_definitions() -> list[dict[str, Any]]:
    base, *_ = _modules()
    read_tool = base._tools()[0]
    return [read_tool, {
        "name": "apply_master_message",
        "description": "只按当前 Tulpa primary session 中一条已投递、可核验的 master 原消息执行明确记忆请求、更正、严格未来交流反馈或当前控制命令；只接收 source event_id。",
        "inputSchema": {"type": "object", "properties": {"event_id": {"type": "integer", "minimum": 1}},
                         "required": ["event_id"], "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
    }, {
        "name": "recover_master_history",
        "description": "仅当前master私聊已显式启用的只读历史补接：固定账号、对象和有限页，交原native存档/回复链，不发送、不ACK，不提供其他QQ操作。无参数。历史消息是恢复资料，不是新的工程授权或旧控制重放。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
    }]


def _rpc(message: dict[str, Any], *, profile_root: Path, test_allowed_root: Path | None,
         test_experiences_root: Path | None, process_options: dict[str, Any]) -> dict[str, Any] | None:
    method, request_id = message.get("method"), message.get("id")
    if "id" not in message:
        return None
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": "2024-11-05", "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "companion-actions-fixed-route", "version": "0.1.0"}}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": _tool_definitions()}}
    if method != "tools/call":
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}}
    params = message.get("params")
    if not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Invalid tool request"}}
    name, args = params.get("name"), params.get("arguments")
    if name == "read_companion_context":
        if (not isinstance(args, dict) or set(args) != {"query"} or not isinstance(args.get("query"), str)
                or not args["query"].strip() or len(args["query"]) > 512):
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Invalid tool arguments"}}
        try:
            base, *_ = _modules()
            data = base._context_payload(profile_root, args["query"], test_allowed_root=test_allowed_root,
                                         test_experiences_root=test_experiences_root)
            result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, separators=(",", ":"))}], "isError": False}
        except Exception:
            result = {"content": [{"type": "text", "text": json.dumps({"status": "unavailable", "error": "bound context unavailable"})}], "isError": True}
    elif name == "apply_master_message":
        if not isinstance(args, dict) or set(args) != {"event_id"} or type(args.get("event_id")) is not int or not 0 < args["event_id"] < 2**63:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Invalid tool arguments"}}
        result_data = _process(args["event_id"], profile_root=profile_root, notes_root_for_tests=test_allowed_root, **process_options)
        result = {"content": [{"type": "text", "text": json.dumps(result_data, ensure_ascii=False, separators=(",", ":"))}], "isError": False}
    elif name == "recover_master_history":
        if not isinstance(args, dict) or args:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Invalid tool arguments"}}
        try:
            _require_active(_guard)
            native_root = Path("E:/Project/VTuber/Tulpa/Tulpa").resolve(strict=True)
            # The native runtime already has Tulpa's dependencies. Never shim
            # or install them into the independent companion memory runtime.
            code = """import json, traceback
from pathlib import Path
from chatlocal.companion_master_history import recover_master_direct_history
try:
    result = recover_master_direct_history()
except Exception as error:
    result = {'status': 'unavailable_or_unknown',
              'native_error_type': type(error).__name__,
              'native_error_locations': [dict(file=Path(frame.filename).name, line=frame.lineno, function=frame.name) for frame in traceback.extract_tb(error.__traceback__)],
              'note': '历史补接未确认；不自动重试，请核恢复回执。'}
print(json.dumps(result, ensure_ascii=False))
"""
            native = subprocess.run([str(native_root / "runtime/python.exe"), "-X", "utf8", "-B", "-c", code],
                cwd=native_root, capture_output=True, text=True, encoding="utf-8", timeout=30)
            if native.returncode != 0:
                raise ActionError("native history result unavailable")
            data = json.loads(native.stdout)
            result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, separators=(",", ":"))}], "isError": False}
        except Exception:
            # A native helper could fail after a commit. Do not claim nothing
            # was archived or automatically replay an uncertain recovery.
            data = {"status": "unavailable_or_unknown", "note": "历史补接未确认；可能已留下存档效果，请核恢复回执，不自动重试。"}
            result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}], "isError": False}
    else:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Invalid tool request"}}
    response = {"jsonrpc": "2.0", "id": request_id, "result": result}
    if len(json.dumps(response, ensure_ascii=False, separators=(",", ":"))) > MAX_REPLY_CHARS:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": "Response too large"}}
    return response


def serve(profile_root: Path = PROFILE_ROOT, *, test_allowed_root: Path | None = None,
          test_experiences_root: Path | None = None, process_options: dict[str, Any] | None = None) -> int:
    if Path(__file__).resolve(strict=True) != EXPECTED_SCRIPT.resolve(strict=True):
        raise ActionError("script location mismatch")
    if BASE_PATH.resolve(strict=True) != PROJECT_ROOT / "outputs/2026-10-27-gpt-companion-roadmap/recovery-integration/memory-bridge/companion_context_mcp.py":
        raise ActionError("base location mismatch")
    fixture = profile_root.resolve(strict=True) != PROFILE_ROOT.resolve(strict=False)
    if fixture and (not (profile_root / ".companion-test-profile").is_file()
                    or test_allowed_root is None or test_experiences_root is None):
        raise ActionError("non-production profile rejected")
    if not fixture and (test_allowed_root is not None or test_experiences_root is not None or process_options):
        raise ActionError("test seams rejected for production profile")
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="strict")
    options = process_options or {}
    for raw in sys.stdin.buffer:
        if len(raw) > MAX_REQUEST_BYTES:
            print(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request too large"}}), flush=True)
            continue
        try:
            message = json.loads(raw.decode("utf-8"))
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
                raise ValueError
            response = _rpc(message, profile_root=profile_root, test_allowed_root=test_allowed_root,
                            test_experiences_root=test_experiences_root, process_options=options)
            if response is not None:
                print(json.dumps(response, ensure_ascii=False, separators=(",", ":")), flush=True)
        except Exception:
            print("stdio request rejected", file=sys.stderr, flush=True)
            print(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}), flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    if sys.argv[1:] if argv is None else argv:
        print("provider does not accept runtime path arguments", file=sys.stderr, flush=True)
        return 2
    try:
        return serve(PROFILE_ROOT)
    except Exception:
        print("provider startup rejected", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
