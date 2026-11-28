"""Read-only adapter for explicitly listed companion memory notes.

The adapter reads only JSON records embedded in Markdown files named by the
caller. It never scans a memory directory and never writes to the notes.
"""

from __future__ import annotations

import json
import importlib.util
import math
import os
import re
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_ALLOWED_MEMORY_ROOT = Path(
    "C:/Users/LocalUser/.codex/memories/extensions/ad_hoc/notes"
)
MAX_FILE_BYTES = 16 * 1024
MAX_SUMMARY_CHARS = 500
MAX_TOTAL_SUMMARY_CHARS = 1200
MAX_SELECTED_JSON_CHARS = 2200
MAX_RECORDS_PER_FILE = 256
MAX_UNINDEXED_NOTES = 32
MAX_ERRORS = 128
MAX_TAGS = 32
MAX_SOURCE_REFS = 32
JSON_FENCE = re.compile(r"```json\s*\n(.*?)\n```", re.IGNORECASE | re.DOTALL)
HAN_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
WORD = re.compile(r"[a-z0-9]+(?:['’_-][a-z0-9]+)*", re.IGNORECASE)
LOW_INFORMATION = {
    "", "嗯", "嗯嗯", "哦", "哦哦", "啊", "好", "好的", "行", "可以", "在吗",
    "哈哈", "哈哈哈", "呵呵", "收到", "知道了", "ok", "okay", "嗯好",
}
# These terms are useful in prose but too broad to establish an event match.
# Exact, meaningful tag phrases (for example "共同记忆") remain eligible.
GENERIC_TOKENS = {
    "我", "我们", "你", "你们", "他", "她", "它", "他们", "自己", "共同",
    "今天", "昨天", "最近", "刚才", "开始", "怎么", "怎样", "什么", "如何",
    "记忆", "事情", "经历", "时候", "感觉", "喜欢", "的话", "这个", "那个",
    "的", "了", "和", "与", "在", "是", "有", "过", "吗", "呢", "哦", "嗯",
    "i", "me", "my", "we", "us", "our", "you", "your", "he", "she", "they",
    "it", "the", "a", "an", "and", "or", "of", "to", "in", "on", "about",
    "recently", "today", "yesterday", "shared", "common", "memory", "experience",
}
PREFERENCE_QUESTION_PATTERNS = (
    re.compile(r"我(?:自己)?(?:更)?喜欢.{0,4}(?:什么|哪些|哪种|啥)"),
    re.compile(r"我(?:自己)?(?:更)?偏好.{0,4}(?:什么|哪些|哪种|啥)"),
    re.compile(r"我(?:自己)?有什么(?:偏好|喜好)"),
    re.compile(r"我的(?:偏好|喜好)(?:是什么|有哪些)?"),
)
PREFERENCE_ATTRIBUTION_PREFIX = re.compile(r"^\s*master明确表达偏好\s*[:：]\s*", re.IGNORECASE)
KINDS = {"preference", "shared_experience", "personal_experience", "interest"}
STATUSES = {"active", "retired"}


def _load_catalog():
    catalog_path = Path(__file__).resolve().with_name("companion_memory_catalog.py")
    spec = importlib.util.spec_from_file_location("_companion_recall_catalog", catalog_path)
    if spec is None or spec.loader is None:
        raise RuntimeError("catalog unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _error(errors: list[str], index: int | None, reason: str) -> None:
    if len(errors) >= MAX_ERRORS:
        return
    prefix = f"memory_notes[{index}]: " if index is not None else ""
    errors.append(prefix + reason)


def _safe_path(value: Any, allowed_root: Path) -> Path | None:
    if not isinstance(value, str) or not value.strip():
        return None
    candidate = Path(value)
    if not candidate.is_absolute() or candidate.suffix.lower() != ".md":
        return None
    try:
        # Reject symlinks in every existing component, including the note itself.
        probe = Path(candidate.anchor)
        for part in candidate.parts[1:]:
            probe = probe / part
            if probe.is_symlink():
                return None
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(allowed_root)
        if not resolved.is_file():
            return None
        return resolved
    except (OSError, RuntimeError, ValueError):
        return None


def _han_bigrams(text: str) -> set[str]:
    result: set[str] = set()
    for run in HAN_RUN.findall(text):
        if len(run) == 1:
            result.add(run)
        else:
            result.update(run[i : i + 2] for i in range(len(run) - 1))
    return result


def _tokens(text: str) -> set[str]:
    return _han_bigrams(text) | {token.casefold() for token in WORD.findall(text)}


def _query_is_low_information(query: str) -> bool:
    compact = re.sub(r"[\W_]+", "", query, flags=re.UNICODE).casefold()
    return compact in LOW_INFORMATION


def _is_explicit_preference_question(query: str) -> bool:
    compact = re.sub(r"[\s，。！？、,:;?!]+", "", query.casefold())
    return any(pattern.search(compact) for pattern in PREFERENCE_QUESTION_PATTERNS)


def _preference_match_text(record: dict[str, Any]) -> str:
    summary = record["summary"]
    if record["kind"] == "preference":
        summary = PREFERENCE_ATTRIBUTION_PREFIX.sub("", summary, count=1)
    return " ".join([summary, *record["tags"]])


@lru_cache(maxsize=1)
def _style_classifier():
    path = Path(__file__).resolve().with_name("companion_style_feedback.py")
    spec = importlib.util.spec_from_file_location("_companion_style_projection", path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    classifier = getattr(module, "_style_category", None)
    return classifier if callable(classifier) else None


def _style_category_for_record(record: dict[str, Any]) -> str | None:
    """Project verified owner style preferences independently of query wording.

    Older registered notes used a human-readable QQ source reference, while
    newer records use a normalized ``qq-message-id`` reference.  The exact
    owner thread is already enforced by _validate_record; this additional
    metadata gate keeps ordinary preferences and one-off experiences out.
    """
    refs = record.get("source_refs", [])
    owner_qq_source = any(
        isinstance(ref, str) and (
            ref.startswith("qq-message-id:")
            or re.match(r"^已验证本人QQ私聊message_id=-?\d+(?:，|;)", ref) is not None
        )
        for ref in refs
    )
    tags = record.get("tags", [])
    style_feedback = any(tag in {"语气反馈", "说话方式", "交流方式", "assistant-style:tone"}
                         for tag in tags if isinstance(tag, str))
    if record.get("kind") != "preference" or not owner_qq_source or not style_feedback:
        return None
    summary = record.get("summary")
    if not isinstance(summary, str):
        return None
    prefix = PREFERENCE_ATTRIBUTION_PREFIX
    content = prefix.sub("", summary, count=1)
    try:
        classifier = _style_classifier()
        value = classifier(content) if callable(classifier) else None
        natural_chat_feedback = any(tag in {"人机味", "日常聊天", "自然交流", "natural-chat"}
                                    for tag in tags if isinstance(tag, str))
        if value == "tone" and style_feedback and natural_chat_feedback:
            return "owner_style"
        if isinstance(value, str):
            return value
        # A registered owner style-feedback tag is a semantic classification
        # already made at capture time; do not require its summary to repeat a
        # fixed natural-language template.
        if style_feedback and natural_chat_feedback:
            return "owner_style"
        return None
    except Exception:
        return None


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _validate_record(raw: Any, thread_id: str) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(raw, dict):
        return None, "record not object"
    required_strings = ("id", "scope", "kind", "status", "summary")
    if any(not isinstance(raw.get(key), str) or not raw[key].strip() for key in required_strings):
        return None, "required field missing"
    if raw["scope"] != f"thread:{thread_id}":
        return None, "foreign scope"
    if raw["kind"] not in KINDS or raw["status"] not in STATUSES:
        return None, "invalid kind or status"
    if len(raw["id"]) > 200 or len(raw["summary"]) > MAX_SUMMARY_CHARS:
        return None, "field limit exceeded"
    occurred = _parse_time(raw.get("occurred_at"))
    if occurred is None:
        return None, "invalid occurred_at"
    source_refs = raw.get("source_refs")
    if not isinstance(source_refs, list) or not source_refs or len(source_refs) > MAX_SOURCE_REFS:
        return None, "source_refs required"
    if any(not isinstance(ref, str) or not ref.strip() or len(ref) > 500 for ref in source_refs):
        return None, "invalid source_refs"
    tags = raw.get("tags")
    if not isinstance(tags, list) or len(tags) > MAX_TAGS:
        return None, "invalid tags"
    if any(not isinstance(tag, str) or not tag.strip() or len(tag) > 100 for tag in tags):
        return None, "invalid tags"
    importance = raw.get("importance")
    if isinstance(importance, bool) or not isinstance(importance, (int, float)):
        return None, "invalid importance"
    if not math.isfinite(float(importance)) or not 0 <= float(importance) <= 1:
        return None, "invalid importance"
    supersedes = raw.get("supersedes")
    if not isinstance(supersedes, list) or len(supersedes) > MAX_RECORDS_PER_FILE:
        return None, "invalid supersedes"
    if any(not isinstance(item, str) or not item.strip() or len(item) > 200 for item in supersedes):
        return None, "invalid supersedes"
    supersedes = list(dict.fromkeys(supersedes))
    if raw["status"] == "retired" and not supersedes:
        return None, "retired record needs supersedes"
    record = {
        "id": raw["id"].strip(),
        "scope": raw["scope"],
        "kind": raw["kind"],
        "status": raw["status"],
        "summary": raw["summary"].strip(),
        "occurred_at": raw["occurred_at"].strip(),
        "_time": occurred,
        "source_refs": [ref.strip() for ref in source_refs],
        "tags": [tag.strip() for tag in tags],
        "importance": float(importance),
        "supersedes": supersedes,
    }
    return record, None


def _read_file(path: Path) -> tuple[list[Any] | None, str | None]:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None, "file too large"
        with path.open("rb") as stream:
            raw = stream.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            return None, "file too large"
        text = raw.decode("utf-8")
    except (OSError, UnicodeError):
        return None, "file unreadable"
    blocks = JSON_FENCE.findall(text)
    if len(blocks) != 1:
        return None, "expected one JSON block"
    try:
        document = json.loads(blocks[0])
    except (json.JSONDecodeError, RecursionError):
        return None, "invalid JSON"
    if not isinstance(document, dict) or document.get("schema") != "companion-memory-update-v1":
        return None, "invalid schema"
    records = document.get("records")
    if not isinstance(records, list) or len(records) > MAX_RECORDS_PER_FILE:
        return None, "invalid records"
    return records, None


def _match_score(record: dict[str, Any], query: str, query_tokens: set[str], now: datetime,
                 *, protected=False) -> tuple[float, str] | None:
    if not query.strip():
        return None
    folded_query = query.casefold()
    phrase_hits = [
        tag for tag in record["tags"]
        if tag.casefold() not in GENERIC_TOKENS and tag.casefold() in folded_query
    ]
    useful_query_tokens = {token for token in query_tokens if token.casefold() not in GENERIC_TOKENS}
    record_tokens = {
        token for token in _tokens(_preference_match_text(record))
        if token.casefold() not in GENERIC_TOKENS
    }
    token_hits = useful_query_tokens & record_tokens
    is_preference = record["kind"] == "preference"
    preference_question = is_preference and _is_explicit_preference_question(query)
    single_preference_term = (
        is_preference and len(useful_query_tokens) == 1 and token_hits == useful_query_tokens
    )
    # One broad lexical overlap is weak evidence. A concrete tag phrase can
    # stand alone; non-preference records still need two distinct informative tokens.
    # A single precise term is enough only for a preference record, and explicit
    # first-person preference questions can retrieve preference-kind records.
    if not phrase_hits and len(token_hits) < 2 and not single_preference_term and not preference_question:
        return None
    relevance = len(token_hits) + 2.0 * len(phrase_hits)
    age_days = max(0.0, (now - record["_time"]).total_seconds() / 86400)
    exact = folded_query.strip().rstrip("？?。！!") in _preference_match_text(record).casefold()
    explicit = re.search(r"还记得|记不记得|回忆一下|以前(?:提|说|聊)|上次(?:提|说|聊)|do you remember|recall", folded_query)
    freshness = 1.0 if protected or is_preference or record["supersedes"] or exact or explicit else 1.0 / (1.0 + age_days / 365.0)
    score = relevance * 4.0 + record["importance"] * 2.0 + freshness
    evidence = []
    if preference_question:
        evidence.append("explicit preference question")
    if phrase_hits:
        evidence.append("tag phrase: " + ", ".join(phrase_hits[:3]))
    if single_preference_term:
        evidence.append("preference term: " + ", ".join(sorted(token_hits)))
    elif token_hits:
        evidence.append("token match: " + ", ".join(sorted(token_hits)[:5]))
    return score, "; ".join(evidence)


def recall(
    config: dict[str, Any],
    query: str = "",
    now_iso: str | None = None,
    *,
    allowed_memory_root: str | Path | None = None,
    runtime_root: str | Path | None = None,
) -> dict[str, Any]:
    """Recall up to three scoped records from explicit notes and an optional thread catalog.

    ``allowed_memory_root`` exists for isolated tests. Production callers should
    omit it so reads remain confined to the fixed user notes directory.
    """
    result: dict[str, Any] = {
        "selected": [], "omitted": [], "superseded": [], "errors": [], "total_summary": "",
        "trace": {"selected": [], "omitted": [], "superseded": []},
    }
    errors: list[str] = result["errors"]
    if not isinstance(config, dict):
        _error(errors, None, "config invalid")
        return result
    thread_id = config.get("thread_id")
    if not isinstance(thread_id, str) or not thread_id.strip():
        _error(errors, None, "thread_id required")
        return result
    if not isinstance(query, str):
        _error(errors, None, "query invalid")
        query = ""
    query = query[:2000]
    paths = config.get("memory_notes", [])
    if not isinstance(paths, list):
        _error(errors, None, "memory_notes invalid")
        return result
    try:
        allowed = Path(allowed_memory_root) if allowed_memory_root is not None else DEFAULT_ALLOWED_MEMORY_ROOT
        if not allowed.is_absolute():
            _error(errors, None, "allowed root invalid")
            return result
        probe = Path(allowed.anchor)
        for part in allowed.parts[1:]:
            probe = probe / part
            if probe.is_symlink():
                _error(errors, None, "allowed root unavailable")
                return result
        allowed = allowed.resolve(strict=True)
        if not allowed.is_dir():
            _error(errors, None, "allowed root unavailable")
            return result
    except (OSError, RuntimeError):
        if paths:
            _error(errors, None, "allowed root unavailable")
        return result

    by_id: dict[str, dict[str, Any]] = {}
    conflicts: set[str] = set()
    declared_supersedes: set[str] = set()
    retired_from_catalog: set[str] = set()
    catalog = None
    catalog_reader = None
    known_catalog_paths: set[str] = set()
    catalog_unreadable = False
    if runtime_root is not None:
        try:
            catalog_reader = _load_catalog()
            catalog = catalog_reader.read_catalog(runtime_root, thread_id, allowed_root=allowed)
            if catalog["status"] == "ready":
                known_catalog_paths = catalog["known_paths"]
        except Exception:
            _error(errors, None, "catalog unavailable")
            catalog_unreadable = True
    if catalog is not None and catalog["status"] not in {"ready", "uninitialized"}:
        _error(errors, None, "catalog unavailable")
        catalog_unreadable = True
    total_seen = 0
    unindexed = [(index, raw_path) for index, raw_path in enumerate(paths)
                 if not isinstance(raw_path, str) or os.path.normcase(os.path.abspath(raw_path)) not in known_catalog_paths]
    if not catalog_unreadable and len(unindexed) > MAX_UNINDEXED_NOTES:
        _error(errors, None, "too many memory notes")
        unindexed = []
    for index, raw_path in unindexed if not catalog_unreadable else []:
        path = _safe_path(raw_path, allowed)
        if path is None:
            _error(errors, index, "path rejected")
            continue
        raw_records, problem = _read_file(path)
        if problem:
            _error(errors, index, problem)
            continue
        for record_index, raw_record in enumerate(raw_records or []):
            total_seen += 1
            record, problem = _validate_record(raw_record, thread_id)
            if problem:
                if problem != "foreign scope":
                    _error(errors, index, f"record[{record_index}] {problem}")
                result["omitted"].append({
                    "source_index": index, "record_index": record_index, "reason": problem,
                })
                continue
            assert record is not None
            # A valid same-scope replacement declaration remains authoritative
            # for blocking the old value even if this replacement ID conflicts.
            declared_supersedes.update(record["supersedes"])
            previous = by_id.get(record["id"])
            if previous is not None:
                old_cmp = {k: v for k, v in previous.items() if k != "_time"}
                new_cmp = {k: v for k, v in record.items() if k != "_time"}
                if old_cmp != new_cmp:
                    conflicts.add(record["id"])
                    by_id.pop(record["id"], None)
                    _error(errors, index, "conflicting record id")
                    result["omitted"].append({"id": record["id"], "reason": "conflicting record id"})
                continue
            if record["id"] not in conflicts:
                by_id[record["id"]] = record

    if catalog is not None:
        try:
            if catalog["status"] == "ready":
                conflicts.update(catalog["conflicts"])
                declared_supersedes.update(catalog["declared_supersedes"])
                retired_from_catalog.update(catalog["retired_ids"])
                for catalog_index, record_value in enumerate(catalog["records"]):
                    record, problem = _validate_record(record_value, thread_id)
                    if problem or record is None:
                        _error(errors, None, "catalog record invalid")
                        continue
                    previous = by_id.get(record["id"])
                    if previous is not None:
                        old_cmp = {k: v for k, v in previous.items() if k != "_time"}
                        new_cmp = {k: v for k, v in record.items() if k != "_time"}
                        if old_cmp != new_cmp:
                            conflicts.add(record["id"])
                            by_id.pop(record["id"], None)
                        continue
                    if record["id"] not in conflicts:
                        by_id[record["id"]] = record
                for problem in catalog["errors"]:
                    _error(errors, None, problem)
            elif catalog["status"] != "uninitialized":
                _error(errors, None, "catalog unavailable")
        except Exception:
            _error(errors, None, "catalog unavailable")

    superseded_ids: set[str] = set()
    retired_ids: set[str] = set()
    for record in by_id.values():
        if record["status"] == "retired":
            retired_ids.add(record["id"])
        superseded_ids.update(record["supersedes"])
    retired_ids.update(retired_from_catalog)
    hidden_ids = superseded_ids | retired_ids | conflicts | declared_supersedes
    for record_id in sorted(hidden_ids):
        result["superseded"].append({"id": record_id, "reason": "superseded or retired"})
    result["trace"]["superseded"] = [row["id"] for row in result["superseded"]]

    active = [
        record for record in by_id.values()
        if record["status"] == "active" and record["id"] not in hidden_ids
    ]
    forgotten = (catalog or {}).get("forgotten_qq_sources")
    protected_sources = (catalog or {}).get("protected_qq_sources")
    if forgotten and catalog_reader:
        active = [record for record in active if not catalog_reader.matches_owner_qq_source(record, forgotten)]
    try:
        now = _parse_time(now_iso) if now_iso is not None else datetime.now(timezone.utc)
        if now is None:
            raise ValueError
    except (TypeError, ValueError):
        _error(errors, None, "now_iso invalid")
        return result
    style_rows = [(record, _style_category_for_record(record)) for record in active]
    style_preferences = sorted(
        (record for record, category in style_rows if category is not None),
        key=lambda record: (record["_time"], record["id"]), reverse=True,
    )
    selected_style = style_preferences[:2]
    preferences = sorted(
        (record for record in active if record["kind"] == "preference"
         and _style_category_for_record(record) is None),
        key=lambda record: (record["importance"], record["_time"], record["id"]),
        reverse=True,
    )
    anchor = preferences[0] if preferences else None
    low_information = _query_is_low_information(query)
    query_tokens = _tokens(query)
    ranked: list[tuple[float, dict[str, Any], str]] = []
    selected_style_ids = {record["id"] for record in selected_style}
    for record in active:
        if record["id"] in selected_style_ids:
            continue
        protected = bool(protected_sources and catalog_reader
                         and catalog_reader.matches_owner_qq_source(record, protected_sources))
        matched = _match_score(record, query, query_tokens, now, protected=protected)
        if matched:
            ranked.append((matched[0], record, matched[1]))
        elif record is not anchor:
            result["omitted"].append({"id": record["id"], "reason": "no query evidence"})
    ranked.sort(key=lambda item: (item[0], item[1]["_time"], item[1]["id"]), reverse=True)

    candidates: list[tuple[dict[str, Any], str]] = [
        (record, "explicit assistant-style preference") for record in selected_style
    ]
    if not low_information:
        candidates.extend((record, reason) for _, record, reason in ranked)
    elif ranked:
        result["omitted"].extend({"id": record["id"], "reason": "low information query"} for _, record, _ in ranked)
    if anchor is not None and all(record["id"] != anchor["id"] for record, _ in candidates):
        candidates.append((anchor, "stable preference anchor"))

    total_summary = ""
    for record, reason in candidates:
        if len(result["selected"]) >= 3:
            break
        selected = {
            "id": record["id"], "kind": record["kind"], "summary": record["summary"],
            "occurred_at": record["occurred_at"], "source_refs": list(record["source_refs"]),
            "tags": list(record["tags"]),
            **({"style_category": _style_category_for_record(record)}
               if _style_category_for_record(record) is not None else {}),
            "reason": reason,
        }
        line = f"- [{selected['kind']} · {selected['occurred_at']}] {selected['summary']}"
        next_summary = line if not total_summary else total_summary + "\n" + line
        next_selected = [*result["selected"], selected]
        encoded_selected = json.dumps(next_selected, ensure_ascii=False, separators=(",", ":"))
        if (len(next_summary) > MAX_TOTAL_SUMMARY_CHARS
                or len(encoded_selected) > MAX_SELECTED_JSON_CHARS):
            result["omitted"].append({"id": record["id"], "reason": "summary budget"})
            continue
        total_summary = next_summary
        result["selected"].append(selected)
    selected_ids = {item["id"] for item in result["selected"]}
    for record in active:
        if record["id"] not in selected_ids and not any(row.get("id") == record["id"] for row in result["omitted"]):
            result["omitted"].append({"id": record["id"], "reason": "selection limit"})
    result["trace"]["selected"] = [item["id"] for item in result["selected"]]
    result["trace"]["omitted"] = list(result["omitted"])
    result["total_summary"] = total_summary
    return result
