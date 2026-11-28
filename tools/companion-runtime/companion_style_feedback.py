#!/usr/bin/env python3
"""Capture only explicit, future-directed master feedback about assistant style."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_INPUT_BYTES = 8192
MAX_TEXT_CHARS = 500
STYLE_TAG = "assistant-style:"
# Deliberately bounded grammar: the entire utterance must consist of an
# assistant-directed ongoing request and known style clauses. No substring
# extraction, inferred personal preference, or arbitrary trailing prose.
QUOTES = set("\"'“”‘’「」『』《》〈〉")
UNSAFE_CONTENT = re.compile(
    r"验证码|密码|口令|密钥|token|secret|api.?key|身份证|银行卡|手机号|电话号码|"
    r"今天|这次|这一次|此刻|暂时|现在|假设|如果|要是|万一|翻译|润色|写作|"
    r"代码|工程|权限|声线|语音|TTS|群聊|部署|配置|记忆|保存|写入|赞同|反对",
    re.IGNORECASE,
)
LEAD = re.compile(r"^(?:(?:以后|今后|往后)(?:请)?(?:你)?|(?:我)?希望你(?:以后)?|(?:请)?你(?:以后|今后)|(?=跟我聊天))")
FREQUENCY = r"(?:每(?:条(?:消息)?|句(?:话)?|次(?:回复)?|个回复)都?|老是|总是|一直)?"
LIMIT = r"(?:别|不要|不用|不必|少|少一点|少点)"
EXCHANGE = r"(?:(?:跟我|和我)(?:聊(?:天|日常)?|说话)(?:时|的时候|得)?|回复(?:我|时)?|说话(?:时)?|语气|口吻)?"
STYLE_CLAUSES = (
    ("questions", re.compile(LIMIT + FREQUENCY + r"(?:反问|追问|提问|问我)(?:我)?(?:问题)?")),
    ("questions", re.compile(LIMIT + FREQUENCY + r"(?:用)?问号收尾")),
    ("questions", re.compile(r"(?:别|不要)(?:问|询问)(?:我|我的)?住址")),
    ("emoji", re.compile(LIMIT + FREQUENCY + r"(?:用|加|发)?(?:一点|一些|点)?(?:表情|emoji)", re.I)),
    ("address", re.compile(LIMIT + FREQUENCY + r"(?:喊|叫|称呼)(?:我)?master", re.I)),
    ("tone", re.compile(EXCHANGE + r"自然(?:一点|一些|点)?")),
    ("tone", re.compile(r"(?:别|不要)(?:像|弄得像)(?:工作)?汇报")),
    ("tone", re.compile(EXCHANGE + LIMIT + FREQUENCY + r"(?:点评(?:我|别人)?|(?:写|做)?(?:自我)?检讨)")),
    ("verbosity", re.compile(EXCHANGE + r"(?:简洁(?:一点|一些|点)?|别啰嗦|不要啰嗦|少说一点)")),
)
# This is a scoped exception to the immediately preceding question request,
# not a generic conditional-text permission. Its exact wording is preserved.
QUESTION_EXCEPTION = re.compile(r"但严肃讨论(?:需要|需)澄清时可以问")
ATTRIBUTED_SPEECH = re.compile(r"(?:同事|朋友|别人|有人|他们|她|他)(?:跟我)?(?:说|提到)|转述|听说|引用")
FUTURE_SCOPE = re.compile(r"(?:以后|今后|往后)")
OWNER_CONVERSATION = re.compile(r"跟我聊(?:天)?")
STYLE_LIMITATION = re.compile(r"(?:别|不要|不想|不用|少)(?:老是|总是|一直|老)?(?:听|用|做)?")
STYLE_ACTION = re.compile(r"(?:客服式(?:回复|说话)?|解释|汇报|追问|提问)")



class CaptureError(Exception):
    pass


def _durable_owner_natural_style(text: str) -> bool:
    return (ATTRIBUTED_SPEECH.search(text) is None
            and FUTURE_SCOPE.search(text) is not None
            and OWNER_CONVERSATION.search(text) is not None
            and STYLE_LIMITATION.search(text) is not None
            and STYLE_ACTION.search(text) is not None)


def _json_file(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except Exception:
        return None


def _stopped(root: Path) -> bool:
    return any((root / name).exists() for name in ("worker-private.stop", "worker-private.user-stop"))


def _style_category(text: str) -> str | None:
    value = text.strip()
    if not 5 <= len(value) <= MAX_TEXT_CHARS:
        return None
    if any(char in QUOTES for char in value) or UNSAFE_CONTENT.search(value):
        return None
    # A conversational preference can be split across clauses: an immediate
    # dislike followed by a durable, owner-directed request. Keep the grammar
    # structural (time + recipient + limitation + style action), not a list of
    # memorized sentences. Reported speech is content, not owner guidance.
    if _durable_owner_natural_style(value):
        return "tone"
    lead = LEAD.match(value)
    if lead is None:
        return None
    body = value[lead.end():]
    # This explicit recipient supplies the ongoing conversational scope even
    # without a future adverb, e.g. 跟我聊天少用一点表情.
    if body.startswith("跟我聊天"):
        body = body[len("跟我聊天"):]
    clauses = re.split(r"[，,。；;！!]", body)
    if clauses and clauses[-1] == "":
        clauses.pop()
    categories: list[str] = []
    for clause in clauses:
        clause = clause.strip()
        if categories and categories[-1] == "questions" and QUESTION_EXCEPTION.fullmatch(clause):
            continue
        category = next((name for name, pattern in STYLE_CLAUSES if pattern.fullmatch(clause)), None)
        if category is None:
            return None
        categories.append(category)
    return categories[0] if categories else None


def _safe_message_id(value: Any) -> str | None:
    # QQ transport uses integer IDs; retain numeric strings for the existing
    # CLI contract but never accept floats, booleans or source-like free text.
    if type(value) is int:
        number = value
    elif isinstance(value, str) and re.fullmatch(r"-?(?:0|[1-9][0-9]{0,15})", value):
        number = int(value)
    else:
        return None
    return str(number) if abs(number) <= 9007199254740991 else None


def _load_local(name: str) -> Any:
    path = Path(__file__).resolve().with_name(name)
    spec = importlib.util.spec_from_file_location(f"_style_feedback_{name[:-3]}", path)
    if spec is None or spec.loader is None:
        raise CaptureError("error")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def capture(root_value: str | Path, session_id: str, input_value: str, *,
            notes_root_for_tests: str | Path | None = None,
            publisher: Any = None, reader: Any = None) -> dict[str, Any]:
    # Authorization and stop gates precede input inspection, parsing, and writes.
    try:
        root = Path(root_value).resolve(strict=True)
        if not root.is_dir():
            return {"status": "error"}
        worker = _json_file(root / "worker-private.json")
        if worker is None:
            return {"status": "error"}
        if worker.get("capture_style_feedback") is not True:
            return {"status": "disabled"}
        if worker.get("enabled") is not True:
            return {"status": "disabled"}
        if worker.get("thread_id") != session_id:
            return {"status": "foreign"}
        if _stopped(root):
            return {"status": "cancelled"}
        qq = _json_file(root / "qq-private.json")
        if qq is None:
            return {"status": "error"}
        if (qq.get("enabled") is not True or qq.get("thread_id") != session_id
                or not str(qq.get("master_qq", "")).isdigit()
                or not str(qq.get("bot_qq", "")).isdigit()):
            return {"status": "disabled" if qq.get("thread_id") == session_id else "foreign"}
        # The caller passes an owned staging basename, never an arbitrary path.
        rel = Path(input_value)
        if rel.is_absolute() or len(rel.parts) != 2 or rel.parts[0].casefold() != "staging" or ".." in rel.parts:
            return {"status": "error"}
        stage = root / "staging"
        if stage.is_symlink() or not stage.is_dir():
            return {"status": "error"}
        candidate = stage / rel.parts[1]
        if candidate.is_symlink() or not candidate.is_file() or candidate.stat().st_size > MAX_INPUT_BYTES:
            return {"status": "error"}
        message = json.loads(candidate.read_text(encoding="utf-8"))
        if not isinstance(message, dict) or set(message) != {"text", "message_id", "occurred_at", "owner_user_id", "bot_user_id"}:
            return {"status": "error"}
        if str(message["owner_user_id"]) != str(qq["master_qq"]) or str(message["bot_user_id"]) != str(qq["bot_qq"]):
            return {"status": "foreign"}
        text = message["text"]
        message_id = _safe_message_id(message["message_id"])
        occurred_at = message["occurred_at"]
        if not isinstance(text, str) or message_id is None:
            return {"status": "ignored"}
        try:
            when = datetime.fromisoformat(str(occurred_at).replace("Z", "+00:00"))
            if when.tzinfo is None or when.utcoffset() is None:
                raise ValueError
            occurred_at = when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except Exception:
            return {"status": "ignored"}
        category = _style_category(text)
        if category is None:
            return {"status": "ignored"}
        if _stopped(root):
            return {"status": "cancelled"}
        current_worker = _json_file(root / "worker-private.json")
        current_qq = _json_file(root / "qq-private.json")
        if (not current_worker or current_worker.get("capture_style_feedback") is not True
                or current_worker.get("enabled") is not True or current_worker.get("thread_id") != session_id
                or not current_qq or current_qq.get("enabled") is not True
                or current_qq.get("thread_id") != session_id
                or str(current_qq.get("master_qq")) != str(message["owner_user_id"])
                or str(current_qq.get("bot_qq")) != str(message["bot_user_id"])):
            return {"status": "cancelled" if _stopped(root) else "disabled"}

        private_memory = _load_local("companion_private_memory.py")
        recall = _load_local("companion_recall.py")
        journal = _load_local("companion_journal.py")
        config = private_memory._load_config(root, session_id)
        records, _, all_records, _ = private_memory._records(
            config, session_id, notes_root_for_tests, runtime_root=root)
        identity = json.dumps([str(message["owner_user_id"]), session_id, message_id],
                              ensure_ascii=False, separators=(",", ":"))
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
        record_id = f"qq-style-{digest}"
        source_ref = f"qq-message-id:{message_id};occurred_at:{occurred_at};scope:thread:{session_id}"
        summary = f"master明确表达偏好：{text.strip()}"
        same_id = all_records.get(record_id)
        if same_id is not None:
            verified = private_memory.lookup_record(root, session_id, record_id, source_ref,
                allowed_root=notes_root_for_tests)
            if (same_id["summary"] != summary or same_id["kind"] != "preference"
                    or source_ref not in same_id["source_refs"]):
                return {"status": "error"}
            # An old replay remains a duplicate even after a later preference
            # superseded it; it must never publish itself again.
            return {"status": "captured" if verified.get("status") in {"found", "superseded"}
                    else "error", "record_id": record_id, "category": category,
                    "source_message_id": message_id}
        # Same coarse category is not evidence of replacement. Explicit
        # correction remains the existing 更正记忆 path outside this helper.
        supersedes: list[str] = []
        tags = [f"{STYLE_TAG}{category}"]
        if _durable_owner_natural_style(text.strip()):
            tags.extend(("人机味", "日常聊天"))
        record = {
            "id": record_id, "scope": f"thread:{session_id}", "kind": "preference", "status": "active",
            "summary": summary, "occurred_at": occurred_at, "source_refs": [source_ref],
            "tags": tags, "importance": 0.9, "supersedes": supersedes,
        }
        input_name = f"style-feedback-{digest}.json"
        note_name = f"{when.strftime('%Y%m%d-%H%M')}-ruoye-style-feedback-{digest}.md"
        stage_payload = {"schema": "companion-memory-update-v1", "records": [record]}
        stage_path = stage / input_name
        body = json.dumps(stage_payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        if stage_path.exists():
            if stage_path.is_symlink() or stage_path.read_text(encoding="utf-8") != body:
                return {"status": "error"}
        else:
            if _stopped(root):
                return {"status": "cancelled"}
            stage_path.write_text(body, encoding="utf-8")
        try:
            if _stopped(root):
                return {"status": "cancelled"}
            current_worker = _json_file(root / "worker-private.json")
            if not current_worker or current_worker.get("capture_style_feedback") is not True:
                return {"status": "disabled"}
            result = (publisher or journal._publish)(root, session_id, f"staging/{input_name}", note_name,
                notes_root_for_tests=Path(notes_root_for_tests) if notes_root_for_tests is not None else None)
            if result.get("status") not in {"published", "adopted"} or result.get("bound") is not True:
                return {"status": "error"}
            verified = private_memory.verify_record(root, session_id, record_id, summary, source_ref,
                supersedes[0] if supersedes else None, allowed_root=notes_root_for_tests)
            if verified.get("status") != "read_back":
                return {"status": "error"}
            return {"status": "captured", "record_id": record_id, "category": category,
                    "source_message_id": message_id}
        finally:
            try:
                stage_path.unlink()
            except OSError:
                pass
    except Exception:
        return {"status": "error"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--session-id", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("capture")
    command.add_argument("--input", required=True)
    args = parser.parse_args(argv)
    result = capture(args.root, args.session_id, args.input)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result["status"] in {"captured", "ignored", "disabled", "foreign", "cancelled"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
