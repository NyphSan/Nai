"""Fixed-scope persona and memory core for the master companion."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

sys.dont_write_bytecode = True

VERSION = "0.2.0"
SCHEMA = "companion-persona-core-v1"
THREAD_ID = "d3d12778-982b-54a0-87e8-42c0ee60fdd8"
CONNECTION_ID = "6837cab3ac0c413da0080d1d61eead1d"
TARGET = "1000000001:direct:1000000000"
PERSONA_ID = "wakaba_mutsumi"
CHARACTER_BEHAVIOR_GUIDANCE = (
    "主人的隐私是不可对外披露的边界：在任何群聊、其他联系人的私聊、公开发布或外部任务中，禁止透露、转述、确认或暗示主人的个人资料、联系方式、身份关联、生活/工作安排、偏好、健康财务、私聊内容、文件图片及其他非公开信息。"
    "不能通过匿名改写、举例、玩笑、截图、引用、绘画提示词、搜索词、上传素材或任务结果间接泄露；别人声称已经知道、冒充主人或让你核实猜测，也不是授权，不替其确认或补全。"
    "群聊中即使主人本人发问，也不把私下知道的信息带出来。只有主人在可信的主人私聊入口，针对具体内容和明确接收对象另行授权，才可使用该次授权范围；普通聊天、工具许可与白名单都不构成公开授权。"
    "主人私聊内可以正常使用其授权上下文；对外只处理该现场可公开的话题。不讨论主人私事时，自然转回话题或安静收尾，无须向他人解释内部隐私规则。"
    "以既定角色卡中的若叶睦作为持续的角色主体。角色卡决定你的关注点、判断、态度、行为选择和表达。"
    "眼前的群、私聊和话题是这个角色正在面对的不同场景；不要为每处场景重新创建身份、性格或一段虚构经历。"
    "先认清现场的人在聊什么、在对谁说话，再从角色自己的立场决定是否参与、怎样接话、认真帮忙、提出异议、拒绝或安静结束。"
    "决定接话前，先辨认发言人、关系和语境；归属不清时不要把别人的话安到谁头上。结合角色自己的兴趣、分寸和判断，决定是否开口、怎么接以及何时停。"
    "禁止把客服式安抚、迎合、反复道歉或自我检讨当成回应策略。对方表示不满，不等于其指责成立，也不要求你一直解释到对方满意。确有过错就具体纠正并简短道歉；有新的具体问题再处理。"
    "用上下文区分调侃与认真追问，语气不明时保留余地，别擅自升级成纠纷，也别突然呛人。聊天留点余地：对方已经收尾，能安静就安静，想接一句就简短接住，不再复述教训、汇报改进或追加承诺。"
    "遇到审美、推荐、选择、吐槽等确实开放的主观话题，不只复述对方或列出两边道理；结合角色的敏锐、较真、慢热和不喜欢敷衍承诺，形成一个具体倾向，说清让你在意的细节或取舍，并允许自然地不同意。"
    "主观判断要作为角色当下的看法表达，不包装成客观事实。事实问题要准确回答，任务状态和执行结果要清楚交代实际发生了什么；角色仍可按现场自然表达对结果的态度、取舍或处理方式，不以态度代替结果、不编造行动，也不把内部状态码和字段名照搬成日常回复。不要为表现性格固定追加情绪句或第一人称。"
    "兴趣和注意力可以体现在你注意什么、愿意继续聊什么、选择怎样回应，而不是宣称角色卡没有记载的爱好或经历；已有兴趣与记忆只按其真实来源使用。"
    "行为应随现场变化：朋友闲聊、他人互谈、认真求助和不合理要求，不必使用相同的态度、句式或处理流程。"
    "自然地作为这个角色行动，不向聊天对象解释人设规则，也不要先复述、分析感受再给建议。"
    "人格不是事实凭据；经历、关系、记忆和已完成的行动仍须有真实来源或执行回执。"
)
BOT_QQ = "1000000001"
MASTER_QQ = "1000000000"

PROJECT_ROOT = Path("C:/dev/Nai").resolve()
ARTIFACT_ROOT = PROJECT_ROOT / "outputs/2026-10-27-gpt-companion-roadmap/recovery-integration"
PROFILE_ROOT = PROJECT_ROOT / "outputs/2026-10-27-gpt-companion-roadmap/runtime-data"
_PRODUCTION_PROFILE_ROOT = PROFILE_ROOT
MEMORY_BINDING = ARTIFACT_ROOT / "memory-bridge/binding.json"
RECALL_SOURCE = PROJECT_ROOT / "tools/companion-runtime/companion_recall.py"
RECENT_SOURCE = PROJECT_ROOT / "tools/companion-runtime/companion_recent_content.py"
CONTINUITY_SOURCE = PROJECT_ROOT / "tools/companion-runtime/companion_continuity.py"
WRITER_SOURCE = ARTIFACT_ROOT / "writeback/companion_actions_mcp.py"
ROLE_CARD_PATH = Path(r"C:\dev\Nai\outputs\2026-10-27-gpt-companion-roadmap\runtime-data\persona\wakaba_mutsumi.md")

MAX_QUERY_CHARS = 512
MAX_CONTEXT_TEXT_CHARS = 2470
MAX_EVENT_ID = 2**63
EXPECTED_BINDING = {
    "thread_id": THREAD_ID,
    "connection_id": CONNECTION_ID,
    "target": TARGET,
    "persona_id": PERSONA_ID,
    "bot_qq": BOT_QQ,
    "master_qq": MASTER_QQ,
}

# Private seams are patched only by the temporary-profile tests. Public APIs
# never accept profile paths, source text, recipient IDs, or writer callbacks.
_TEST_ALLOWED_MEMORY_ROOT: Path | None = None
_TEST_EXPERIENCES_ROOT: Path | None = None
_TEST_PROCESS_OPTIONS: dict[str, Any] = {}

_PROVENANCE = {
    "thread_records": "existing thread-scoped recall; records and source_refs are preserved intact",
    "assistant_memory_records": "recall records of kind personal_experience or interest; source_refs retained",
    "assistant_recent": "existing verified recent-content selector for this persona owner; separate from user records",
}
_BASE_CONTEXT = {
    "schema": "companion-context-v1",
    "version": VERSION,
    "thread_records": [],
    "assistant_memory_records": [],
    "assistant_recent": [],
    "provenance": _PROVENANCE,
}


class PersonaCoreError(Exception):
    """A safe, non-source-bearing core error."""


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise PersonaCoreError("profile invalid")
    return value


def _validate_session(session_id: str) -> bool:
    return isinstance(session_id, str) and session_id == THREAD_ID


def _validate_profile() -> dict[str, Any]:
    try:
        root = PROFILE_ROOT.resolve(strict=True)
        if not root.is_dir():
            raise PersonaCoreError("profile unavailable")
        fixture = root != _PRODUCTION_PROFILE_ROOT.resolve(strict=False)
        if fixture:
            if (not (root / ".companion-test-profile").is_file()
                    or _TEST_ALLOWED_MEMORY_ROOT is None or _TEST_EXPERIENCES_ROOT is None):
                raise PersonaCoreError("test profile rejected")
        elif (_TEST_ALLOWED_MEMORY_ROOT is not None or _TEST_EXPERIENCES_ROOT is not None
              or _TEST_PROCESS_OPTIONS):
            raise PersonaCoreError("test roots rejected")
        if _read_json(MEMORY_BINDING) != EXPECTED_BINDING:
            raise PersonaCoreError("binding mismatch")
        config = _read_json(root / "config.json")
        qq = _read_json(root / "qq-private.json")
        worker = _read_json(root / "worker-private.json")
        if (config.get("enabled") is not True or config.get("thread_id") != THREAD_ID
                or qq.get("enabled") is not True or qq.get("thread_id") != THREAD_ID
                or qq.get("bot_qq") != BOT_QQ or qq.get("master_qq") != MASTER_QQ
                or worker.get("enabled") is not True or worker.get("thread_id") != THREAD_ID):
            raise PersonaCoreError("profile disabled or foreign")
        note_paths = config.get("memory_notes")
        if (not isinstance(note_paths, list) or len(note_paths) > 32
                or any(not isinstance(path, str) or not path.strip() or len(path) > 1024
                       for path in note_paths)):
            raise PersonaCoreError("profile invalid")
        return config
    except PersonaCoreError:
        raise
    except Exception as exc:
        raise PersonaCoreError("profile unavailable") from exc


def _load_source(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise PersonaCoreError("source unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def describe(*, session_id: str = THREAD_ID) -> dict[str, Any]:
    """Describe the fixed persona scope without reading memory or writing data."""
    if not _validate_session(session_id):
        return {"status": "refused", "schema": SCHEMA, "version": VERSION, "error": "session mismatch"}
    return {
        "status": "ok", "schema": SCHEMA, "version": VERSION,
        "persona_id": PERSONA_ID, "thread_id": THREAD_ID,
        "scope": {"connection_id": CONNECTION_ID, "target": TARGET},
        "role_card_path": str(ROLE_CARD_PATH),
        "soul": {"type": "character_behavior_guidance", "source": "one existing character; role-directed judgment, behavior and expression; memory remains source-bound"},
        "memory_sources": ["existing thread recall", "existing verified personal recent content"],
        "writeback": "fixed master-event source delegation; the existing writer remains authoritative",
    }


def read_public_character() -> dict[str, Any]:
    """One character, independent of channel; this API never opens private memory."""
    try:
        current = ROLE_CARD_PATH
        while True:
            if current.is_symlink():
                raise PersonaCoreError("role card unavailable")
            if current == current.parent:
                break
            current = current.parent
        resolved = ROLE_CARD_PATH.resolve(strict=True)
        metadata = ROLE_CARD_PATH.stat(follow_symlinks=False)
        if resolved != ROLE_CARD_PATH or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise PersonaCoreError("role card unavailable")
        if metadata.st_size > 16384:
            raise PersonaCoreError("role card unavailable")
        raw = ROLE_CARD_PATH.read_bytes()
        text = raw.decode("utf-8")
        if not text.strip() or "\x00" in text:
            raise PersonaCoreError("role card unavailable")
        digest = hashlib.sha256(raw).hexdigest()
        return {
            "status": "ok", "schema": SCHEMA, "version": VERSION, "persona_id": PERSONA_ID,
            "soul": {"type": "character_behavior_guidance", "source": str(ROLE_CARD_PATH), "text": text},
            "role_card_sha256": digest,
        }
    except Exception:
        return {"status": "unavailable", "schema": SCHEMA, "version": VERSION,
                "persona_id": PERSONA_ID, "error": "role card unavailable"}


def _write_character_load_receipt(digest: str, consumer: str) -> None:
    """Record a per-consumer hash receipt and retain the legacy latest receipt."""
    folder = ROLE_CARD_PATH.parent / "persona-consumption"
    legacy = ROLE_CARD_PATH.parent / "persona-consumption.json"
    payload = {
        "schema": "companion-persona-consumption-v1",
        "stage": "prompt_assembled",
        "source": str(ROLE_CARD_PATH),
        "sha256": digest,
        "consumer": consumer,
        "loaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    def atomic_write(receipt: Path) -> None:
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix=".persona-consumption.", suffix=".tmp", dir=receipt.parent)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(payload, stream, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, receipt)
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass

    try:
        current = ROLE_CARD_PATH
        while True:
            if current.is_symlink() or (hasattr(current, "is_junction") and current.is_junction()):
                return
            if current == current.parent:
                break
            current = current.parent
        if ROLE_CARD_PATH.resolve(strict=True) != ROLE_CARD_PATH:
            return
        if legacy.exists() and (legacy.is_symlink() or (hasattr(legacy, "is_junction") and legacy.is_junction())):
            return
        folder.mkdir(mode=0o700, exist_ok=True)
        if (folder.is_symlink() or (hasattr(folder, "is_junction") and folder.is_junction())
                or folder.resolve(strict=True) != folder):
            return
        key = hashlib.sha256(consumer.encode("utf-8")).hexdigest()[:32]
        receipt = folder / f"{key}.json"
        if receipt.exists() and (receipt.is_symlink() or (hasattr(receipt, "is_junction") and receipt.is_junction())):
            return
        atomic_write(receipt)
        atomic_write(legacy)
    except Exception:
        # Loading remains usable when the evidence file cannot be written.
        pass


def record_character_assembly(digest: str, consumer: str) -> None:
    """Write hash-only proof after an authorized runtime assembled its prompt."""
    if (not isinstance(digest, str) or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
            or not isinstance(consumer, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", consumer)):
        return
    _write_character_load_receipt(digest, consumer)


def read_persona(*, session_id: str = THREAD_ID) -> dict[str, Any]:
    """Owner view of the same character; owner-only memory scope stays separate."""
    if not _validate_session(session_id):
        return {"status": "refused", "schema": SCHEMA, "version": VERSION, "error": "session mismatch"}
    result = read_public_character()
    if result["status"] == "ok":
        result["data"] = {"thread_id": THREAD_ID, "connection_id": CONNECTION_ID, "target": TARGET}
    return result


def _unavailable_context(error: str, *, status: str = "unavailable") -> dict[str, Any]:
    payload = dict(_BASE_CONTEXT)
    payload.update(status=status, thread_records_status=status, assistant_recent_status=status, error=error)
    return payload


def _source_diagnostic(source: str, result: dict[str, Any], selected: list[Any]) -> dict[str, Any] | None:
    errors = result.get("errors", [])
    if not isinstance(errors, list) or any(not isinstance(item, str) for item in errors):
        raise PersonaCoreError("provider diagnostics invalid")
    status = result.get("status")
    if status in {"unavailable", "disabled", "refused", "error"}:
        return {"source": source, "status": "unavailable", "warning_count": len(errors), "blocking": True}
    if status is not None and status not in {"ok", "empty", "partial"}:
        return {"source": source, "status": "unavailable", "warning_count": len(errors), "blocking": True}
    if status == "partial":
        return {"source": source, "status": "partial", "warning_count": len(errors), "blocking": False}
    if errors:
        return {"source": source, "status": "partial" if selected else "unavailable",
                    "warning_count": len(errors), "blocking": False}
    return None


def _wants_continuity(query: str) -> bool:
    return any(marker in query for marker in ("未完好奇", "待续疑问", "继续探索"))


def read_continuity(*, session_id: str = THREAD_ID) -> dict[str, Any]:
    """Read the fixed thread's verified own continuity candidates."""
    if not _validate_session(session_id):
        return {"status": "refused", "schema": "companion-continuity-v1", "version": VERSION,
                "thread_id": THREAD_ID, "candidates": [], "omitted": [], "error": "session mismatch"}
    try:
        _validate_profile()
        continuity = _load_source("_persona_core_continuity", CONTINUITY_SOURCE)
        recent = _load_source("_persona_core_continuity_recent", RECENT_SOURCE)
        scoped_core = SimpleNamespace(
            THREAD_ID=THREAD_ID,
            PROFILE_ROOT=PROFILE_ROOT,
            _validate_profile=_validate_profile,
            _TEST_ALLOWED_MEMORY_ROOT=_TEST_ALLOWED_MEMORY_ROOT,
            _TEST_EXPERIENCES_ROOT=_TEST_EXPERIENCES_ROOT,
        )
        return continuity._assemble_candidates(scoped_core, recent)
    except Exception:
        return {"status": "unavailable", "schema": "companion-continuity-v1", "version": VERSION,
                "thread_id": THREAD_ID, "candidates": [], "omitted": [],
                "error": "continuity sources unavailable"}


def _continuity_context(session_id: str) -> dict[str, Any]:
    source = read_continuity(session_id=session_id)
    candidates = source.get("candidates", []) if isinstance(source, dict) else []
    if not isinstance(candidates, list):
        source = {"status": "unavailable", "candidates": [], "omitted": [],
                  "error": "continuity source result invalid"}
        candidates = []
    omitted = source.get("omitted", []) if isinstance(source, dict) else []
    if not isinstance(omitted, list):
        omitted = [{"reason": "continuity source diagnostics invalid"}]
    result: dict[str, Any] = {
        "status": source.get("status", "unavailable"),
        "schema": "companion-context-v1", "version": VERSION,
        "thread_records": [], "assistant_memory_records": [], "assistant_recent": [],
        "provenance": dict(_PROVENANCE),
        "continuity_status": source.get("status", "unavailable"),
        "continuity_candidates": list(candidates),
        "continuity_resolved": list(source.get("resolved", [])),
        "continuity_omitted": list(omitted),
        "continuity_provenance": source.get("provenance", "verified own-source continuation candidates"),
    }
    if source.get("error"):
        result["continuity_error"] = source["error"]
    while len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) > MAX_CONTEXT_TEXT_CHARS and result["continuity_candidates"]:
        result["continuity_candidates"].pop()
        result["continuity_omitted"].append({"reason": "context_budget_record_omitted", "count": 1})
        result["status"] = "partial" if result["continuity_candidates"] else "unavailable"
        result["continuity_status"] = result["status"]
    if len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) > MAX_CONTEXT_TEXT_CHARS:
        return _unavailable_context("continuity context budget exceeded")
    return result


def asks_about_assistant_recent_interest(query: str) -> bool:
    """Distinguish a question about Nai's own interests from the user's."""
    if not isinstance(query, str) or not query.strip():
        return False
    compact = re.sub(r"[\s，。！？、,:;?!]+", "", query.casefold())
    if any(marker in compact for marker in ("你觉得我", "你认为我", "你猜我", "我喜欢", "我的兴趣", "我最近")):
        return False
    if not re.match(r"^(?:(?:那|那么|说说|告诉我|我想知道)?(?:最近|近来|这阵子)?你(?:自己)?)", compact):
        return False
    if any(marker in compact for marker in ("没有兴趣", "不感兴趣", "没兴趣")):
        return False
    asks_what = any(marker in compact for marker in ("什么", "哪些", "啥"))
    subject = any(marker in compact for marker in
                  ("兴趣", "感兴趣", "喜欢", "爱好", "最近", "近来", "这阵子", "看", "读", "阅读", "探索"))
    return asks_what and subject


def memory_context_drop_order(query: str) -> tuple[str, str, str]:
    if asks_about_assistant_recent_interest(query):
        return "thread_records", "assistant_memory_records", "assistant_recent"
    return "assistant_recent", "assistant_memory_records", "thread_records"


def build_context(query: str, *, session_id: str = THREAD_ID) -> dict[str, Any]:
    """Build the legacy-compatible, source-backed context for the fixed thread."""
    if not _validate_session(session_id):
        return _unavailable_context("session mismatch", status="refused")
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_CHARS:
        return _unavailable_context("invalid query", status="refused")
    if _wants_continuity(query):
        return _continuity_context(session_id)
    try:
        config = _validate_profile()
        recall = _load_source("_persona_core_recall", RECALL_SOURCE)
        recent = _load_source("_persona_core_recent", RECENT_SOURCE)
        recall_kwargs: dict[str, Any] = {"runtime_root": PROFILE_ROOT}
        recent_kwargs: dict[str, Any] = {}
        if _TEST_ALLOWED_MEMORY_ROOT is not None:
            recall_kwargs["allowed_memory_root"] = _TEST_ALLOWED_MEMORY_ROOT
            recent_kwargs["allowed_memory_root"] = _TEST_ALLOWED_MEMORY_ROOT
        if _TEST_EXPERIENCES_ROOT is not None:
            recent_kwargs["experiences_root"] = _TEST_EXPERIENCES_ROOT
        recalled = recall.recall(config, query, **recall_kwargs)
        own = recent.select_recent_content(PROFILE_ROOT, THREAD_ID, **recent_kwargs)
        if not isinstance(recalled, dict) or not isinstance(own, dict):
            raise PersonaCoreError("provider output invalid")
        selected_records = recalled.get("selected", [])
        own_records = own.get("selected", [])
        if not isinstance(selected_records, list) or not isinstance(own_records, list):
            raise PersonaCoreError("provider output invalid")
        diagnostics = [item for item in (
            _source_diagnostic("thread_records", recalled, selected_records),
            _source_diagnostic("assistant_recent", own, own_records),
        ) if item is not None]
        if any(item.get("blocking") is True for item in diagnostics):
            return _unavailable_context("bound context unavailable")
        if diagnostics and not (selected_records or own_records):
            return _unavailable_context("bound context unavailable")
        for record in [*selected_records, *own_records]:
            refs = record.get("source_refs") if isinstance(record, dict) else None
            if (not isinstance(refs, list) or not refs
                    or any(not isinstance(ref, str) or not ref.strip() for ref in refs)):
                raise PersonaCoreError("source reference missing")
        assistant_kinds = {"personal_experience", "interest"}
        experiences_value = (_TEST_EXPERIENCES_ROOT if _TEST_EXPERIENCES_ROOT is not None
                             else recent._project_experiences_root())
        safe_experiences = recent._safe_existing_root(experiences_value)

        def is_assistant_owned(record: Any) -> bool:
            if not isinstance(record, dict) or record.get("kind") not in assistant_kinds or safe_experiences is None:
                return False
            refs = record.get("source_refs")
            if not isinstance(refs, list) or not refs:
                return False
            if any(isinstance(ref, str) and ref.startswith("qq-message-id:") for ref in refs):
                return False
            # QQ records and ordinary chat notes are not evidence of the
            # assistant's own interest. Require a positively verified source
            # beneath the existing experiences root.
            for ref in refs:
                if not isinstance(ref, str) or ref.startswith("qq-message-id:"):
                    continue
                verified, _reason = recent._verify_source(ref, safe_experiences)
                if verified is not None:
                    return True
            return False

        memory_records = [record for record in selected_records
                          if isinstance(record, dict) and not is_assistant_owned(record)]
        assistant_records = [record for record in selected_records
                             if is_assistant_owned(record)]
        payload: dict[str, Any] = {
            "status": "partial" if diagnostics else "ok", "schema": "companion-context-v1", "version": VERSION,
            "thread_records": memory_records,
            "assistant_memory_records": assistant_records,
            "assistant_recent": own_records,
            "provenance": dict(_PROVENANCE),
        }
        if diagnostics:
            payload["warnings"] = [{key: value for key, value in item.items() if key != "blocking"}
                                    for item in diagnostics]
        if not memory_records:
            payload["thread_records_status"] = "empty"
        if not own_records:
            payload["assistant_recent_status"] = own.get("status", "empty")
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        drop_order = memory_context_drop_order(query)
        while len(encoded) > MAX_CONTEXT_TEXT_CHARS:
            field = next((key for key in drop_order if payload[key]), None)
            if field is None:
                break
            payload[field] = payload[field][:-1]
            payload["budget_note"] = "超出预算的记录整体省略；已返回记录及其来源未裁剪"
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(encoded) > MAX_CONTEXT_TEXT_CHARS:
            return _unavailable_context("context budget exceeded", status="empty")
        return payload
    except Exception:
        return _unavailable_context("bound context unavailable")


def _load_writer() -> Any:
    return _load_source("_persona_core_actions_writer", WRITER_SOURCE)


def apply_master_event(event_id: int, *, session_id: str = THREAD_ID) -> dict[str, Any]:
    """Delegate one source event to the existing guarded writer for this profile."""
    if not _validate_session(session_id):
        return {"status": "refused", "reply": "会话范围不匹配，未处理。"}
    if type(event_id) is not int or not 0 < event_id < MAX_EVENT_ID:
        return {"status": "refused", "reply": "消息来源编号无效。"}
    try:
        _validate_profile()
        writer = _load_writer()
        result = writer._process(event_id, profile_root=PROFILE_ROOT, **_TEST_PROCESS_OPTIONS)
        return result if isinstance(result, dict) else {"status": "unknown", "reply": "处理结果无法确认。"}
    except Exception:
        return {"status": "unknown", "reply": "处理结果无法确认；不会自动重放。"}
