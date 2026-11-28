#!/usr/bin/env python3
"""Select a tiny set of source-backed assistant experiences/interests."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_OUTPUT_CHARS = 2200
MAX_SELECTED = 2
OWN_KINDS = {"personal_experience", "interest"}
ALLOWED_SOURCE_SUFFIXES = {".json", ".md", ".markdown", ".txt", ".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff"}
sys.dont_write_bytecode = True


def _load_memory_helper() -> Any:
    path = Path(__file__).resolve().with_name("companion_private_memory.py")
    spec = importlib.util.spec_from_file_location("_recent_content_private_memory", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("memory reader unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _project_experiences_root() -> Path:
    project_root = Path(__file__).resolve().parents[2]
    return project_root / "outputs" / "2026-10-27-gpt-companion-roadmap" / "experiences"


def _project_exploration_roots() -> list[Path]:
    """Known bounded stores containing assistant-authored exploration records."""
    project_root = Path(__file__).resolve().parents[2]
    return [
        _project_experiences_root(),
        project_root / "outputs" / "2026-10-31-tulpa-removal" / "nai-experience-live-20261107",
    ]


def _load_exploration_helper() -> Any:
    path = Path(__file__).resolve().with_name("companion_exploration.py")
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location("_recent_content_exploration", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("experience reader unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_LATIN_WORD = re.compile(r"[a-z0-9]{3,}")
_CJK_RUN = re.compile(r"[\u3400-\u9fff]{2,}")
_LATIN_STOP = {"the", "and", "did", "what", "about", "with", "from", "that", "this", "was", "were", "have", "has", "how", "you", "for", "are", "not", "but", "your", "think", "thought", "tell", "me", "please"}
_CJK_STOP = {"这个", "那个", "什么", "怎么", "如何", "是否", "以及", "还有", "因为", "所以", "已经", "可以", "之前", "现在", "觉得", "感觉", "经历", "以前", "相关", "话题", "今天", "请问", "想问"}
_LATIN_GENERIC = {"one", "ones", "common", "result", "results", "task", "tasks", "analysis", "question", "questions", "answer", "answers", "thing", "things", "something", "anything", "recent", "current", "status", "done", "ready", "available", "outcome", "update", "updates", "issue", "issues", "work", "working", "today", "yesterday", "please", "check", "tell", "show", "get", "got", "come", "out", "came", "think", "thought"}
_CJK_GENERIC = {"任务", "分析", "出来", "结果", "看看", "一下", "可以", "这个", "那个", "怎么", "如何", "继续", "刚才", "现在", "事情", "问题", "告诉", "帮我", "务分", "析出", "来吗", "了吗", "来了", "吗?", "什么", "怎么样", "是否", "进度", "准备", "完成", "好了", "报告"}
_EXPLORATION_ID = re.compile(r"^nai-explore-[a-f0-9]{32}$")
MAX_EXPERIENCE_DIRECTORY_ENTRIES = 256
MAX_EXPERIENCE_CANDIDATES = 64


def _relevance_terms(text: str) -> set[str]:
    normalized = text.casefold()
    terms = set(_LATIN_WORD.findall(normalized)) - _LATIN_STOP
    for run in _CJK_RUN.findall(normalized):
        if run not in _CJK_STOP:
            terms.add(run)
        terms.update(run[index:index + 2] for index in range(len(run) - 1)
                     if run[index:index + 2] not in _CJK_STOP)
    return terms


def is_relevant_text(query: str, candidate: str) -> bool:
    """Use a strong Latin anchor or multiple non-generic CJK clues.

    CJK bigrams are intentionally weak: one shared pair such as ``出来`` is
    not enough to inject a personal experience into an unrelated turn.
    """
    if not isinstance(query, str) or not isinstance(candidate, str):
        return False
    q_latin = set(_LATIN_WORD.findall(query.casefold())) - _LATIN_STOP - _LATIN_GENERIC
    c_latin = set(_LATIN_WORD.findall(candidate.casefold())) - _LATIN_STOP - _LATIN_GENERIC
    if q_latin & c_latin:
        return True
    q_cjk: set[str] = set()
    c_cjk: set[str] = set()
    for text, target in ((query, q_cjk), (candidate, c_cjk)):
        for run in _CJK_RUN.findall(text):
            target.update(run[i:i + 2] for i in range(len(run) - 1)
                          if run[i:i + 2] not in _CJK_STOP and run[i:i + 2] not in _CJK_GENERIC)
    return len(q_cjk & c_cjk) >= 2


def select_relevant_experiences(
    prompt: str,
    *,
    exclude_ids: set[str] | None = None,
    experience_roots: list[str | Path] | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Select at most two relevant, source-backed assistant experiences.

    Only the explicit observed quote and assistant reflection fields are used
    for relevance. The source excerpt is validated by the existing exploration
    reader but is never surfaced as instructions or a preference.
    """
    result = {"status": "empty", "selected": [], "errors": []}
    if not isinstance(prompt, str) or not prompt.strip():
        result["errors"] = ["prompt required"]
        return result
    query_terms = _relevance_terms(prompt)
    if not query_terms:
        result["errors"] = ["no topic terms"]
        return result
    try:
        helper = _load_exploration_helper()
        if now_iso is None:
            now = datetime.now(timezone.utc)
        else:
            try:
                now = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
                if now.tzinfo is None:
                    now = None
                else:
                    now = now.astimezone(timezone.utc)
            except (AttributeError, TypeError, ValueError):
                now = None
        if now is None:
            result["errors"] = ["clock invalid"]
            return result
        roots = experience_roots if experience_roots is not None else _project_exploration_roots()
    except Exception:
        result["errors"] = ["experience source unavailable"]
        return result

    excluded = exclude_ids if isinstance(exclude_ids, set) else set()
    candidates: list[tuple[int, datetime, str, dict[str, Any]]] = []
    seen_ids: set[str] = set()
    for root_value in roots:
        safe_root = _safe_existing_root(root_value)
        if safe_root is None:
            continue
        try:
            stat_candidates: list[tuple[int, str]] = []
            with os.scandir(safe_root) as entries:
                for index, entry in enumerate(entries):
                    if index >= MAX_EXPERIENCE_DIRECTORY_ENTRIES:
                        break
                    if (not _EXPLORATION_ID.fullmatch(entry.name)
                            or not entry.is_dir(follow_symlinks=False)):
                        continue
                    try:
                        experience_path = Path(entry.path) / "EXPERIENCE.json"
                        info = experience_path.stat(follow_symlinks=False)
                        if not experience_path.is_file() or info.st_size > 32768:
                            continue
                        stat_candidates.append((info.st_mtime_ns, entry.name))
                    except OSError:
                        continue
            stat_candidates.sort(reverse=True)
            for _, record_id in stat_candidates[:MAX_EXPERIENCE_CANDIDATES]:
                if record_id in excluded or record_id in seen_ids:
                    continue
                try:
                    record = helper._load_prior_record(safe_root, record_id)
                except Exception:
                    continue
                occurred = record.get("_occurred_at")
                if not isinstance(occurred, datetime) or occurred > now:
                    continue
                sources = record.get("sources")
                if (not isinstance(sources, list) or not sources
                        or any(not isinstance(source, str) or not source.startswith("https://")
                               or "qq-message-id:" in source.casefold() for source in sources)):
                    continue
                seen_ids.add(record_id)
                reflection = " ".join(value for value in
                                      (record.get("observed_quote"), record.get("feeling"), record.get("next_interest"))
                                      if isinstance(value, str))
                overlap = query_terms & _relevance_terms(reflection)
                if not is_relevant_text(prompt, reflection):
                    continue
                selected = {
                    "id": record_id,
                    "occurred_at": occurred.isoformat(),
                    "observed_quote": record["observed_quote"],
                    "reflection": record.get("feeling", ""),
                    "next_interest": record.get("next_interest", ""),
                    "sources": sources,
                    "matched_terms": sorted(overlap),
                }
                candidates.append((len(overlap), occurred, record_id, selected))
        except OSError:
            continue

    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    for _, _, _, candidate in candidates:
        if len(result["selected"]) >= MAX_SELECTED:
            break
        trial = result["selected"] + [candidate]
        encoded = json.dumps({"status": "ok", "selected": trial, "errors": []},
                             ensure_ascii=False, separators=(",", ":"))
        if len(encoded) <= MAX_OUTPUT_CHARS:
            result["selected"] = trial
    if result["selected"]:
        result["status"] = "ok"
    else:
        result["errors"] = ["no relevant verified assistant experience"]
    return result


def _safe_existing_root(value: str | Path) -> Path | None:
    root = Path(value)
    if not root.is_absolute():
        return None
    try:
        probe = Path(root.anchor)
        for part in root.parts[1:]:
            probe = probe / part
            if probe.is_symlink():
                return None
        resolved = root.resolve(strict=True)
        return resolved if resolved.is_dir() else None
    except (OSError, RuntimeError):
        return None


def _verify_source(ref: str, experiences_root: Path) -> tuple[str | None, str | None]:
    """Return a canonical in-root source path, without reading its contents."""
    value = ref
    if value.startswith("experience-artifact:"):
        suffix = value.removeprefix("experience-artifact:")
        if "/" not in suffix or "\\" in suffix or ".." in suffix.split("/"):
            return None, "source path unsafe"
        value = str(experiences_root / Path(*suffix.split("/")))
    candidate = Path(value)
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None, "source path unsafe"
    if candidate.suffix.lower() not in ALLOWED_SOURCE_SUFFIXES:
        return None, "source type unsupported"
    try:
        probe = Path(candidate.anchor)
        for part in candidate.parts[1:]:
            probe = probe / part
            if probe.is_symlink():
                return None, "source path symlink"
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(experiences_root)
        if not resolved.is_file():
            return None, "source artifact missing"
        return str(resolved), None
    except ValueError:
        return None, "source path outside experiences root"
    except (OSError, RuntimeError):
        return None, "source artifact missing"


def _pack(status: str, selected: list[dict[str, Any]], errors: list[str], omitted: dict[str, int]) -> dict[str, Any]:
    omitted_rows = [{"reason": reason, "count": count} for reason, count in sorted(omitted.items()) if count > 0]
    return {"status": status, "selected": selected, "errors": errors[:4], "omitted": omitted_rows}


def select_recent_content(
    root: str | Path,
    session_id: str,
    *,
    allowed_memory_root: str | Path | None = None,
    experiences_root: str | Path | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Read configured notes and return at most two verified own records.

    ``allowed_memory_root`` and ``experiences_root`` are isolated-test seams;
    production callers should use their fixed defaults.
    """
    empty = _pack("error", [], [], {})
    if not isinstance(session_id, str) or not session_id.strip():
        empty["errors"] = ["session_id required"]
        return empty
    helper = _load_memory_helper()
    try:
        config = helper._load_config(Path(root), session_id)
    except Exception:
        empty["errors"] = ["config unavailable or foreign"]
        return empty
    # This gate precedes _records(), which is the first operation that opens
    # any whitelisted note file.
    if config.get("enabled") is not True:
        empty["status"] = "disabled"
        empty["errors"] = ["content selector disabled"]
        return empty
    try:
        if allowed_memory_root is None:
            records, _, _, _ = helper._records(config, session_id, runtime_root=Path(root))
        else:
            records, _, _, _ = helper._records(config, session_id, allowed_memory_root, runtime_root=Path(root))
    except Exception:
        empty["errors"] = ["memory notes unavailable or invalid"]
        return empty
    try:
        root_value = experiences_root if experiences_root is not None else _project_experiences_root()
        safe_experiences = _safe_existing_root(root_value)
        if safe_experiences is None:
            empty["errors"] = ["experience source root unavailable"]
            return empty
        now = helper._load_recall()._parse_time(now_iso) if now_iso is not None else datetime.now(timezone.utc)
        if now is None:
            empty["errors"] = ["clock invalid"]
            return empty
    except Exception:
        empty["errors"] = ["experience source root unavailable"]
        return empty

    eligible: list[dict[str, Any]] = []
    omitted: dict[str, int] = {}

    def omit(reason: str) -> None:
        omitted[reason] = omitted.get(reason, 0) + 1

    for record in records:
        if record["kind"] not in OWN_KINDS:
            omit("record kind not assistant-owned")
            continue
        if record["_time"] > now:
            omit("record timestamp is in the future")
            continue
        refs = record["source_refs"]
        # QQ message refs are master-authored evidence and cannot establish
        # an assistant-owned interest or personal experience.
        if any(ref.startswith("qq-message-id:") for ref in refs):
            omit("QQ source is not assistant-owned evidence")
            continue
        verified_refs: list[str] = []
        source_reasons: dict[str, int] = {}
        for ref in refs:
            verified, reason = _verify_source(ref, safe_experiences)
            if verified is not None:
                verified_refs.append(verified)
            elif reason:
                source_reasons[reason] = source_reasons.get(reason, 0) + 1
        if not verified_refs:
            reason = sorted(source_reasons)[0] if source_reasons else "source reference missing"
            omit(reason)
            continue
        eligible.append({
            "id": record["id"],
            "kind": record["kind"],
            "occurred_at": record["occurred_at"],
            "summary": record["summary"],
            "source_refs": list(dict.fromkeys(verified_refs)),
        })

    # The memory helper already resolves duplicates and supersession, but keep
    # deterministic ordering explicit for callers.
    record_times = {record["id"]: record["_time"] for record in records}
    eligible.sort(key=lambda item: (record_times[item["id"]], item["id"]), reverse=True)

    selected: list[dict[str, Any]] = []
    for candidate in eligible:
        if len(selected) >= MAX_SELECTED:
            omit("selection limit reached")
            continue
        trial = selected + [candidate]
        status = "ok" if trial else "empty"
        encoded = json.dumps(_pack(status, trial, [], omitted), ensure_ascii=False, separators=(",", ":"))
        if len(encoded) <= MAX_OUTPUT_CHARS:
            selected = trial
        else:
            omit("output budget exceeded; whole record omitted")
    status = "ok" if selected else "empty"
    result = _pack(status, selected, [] if selected else ["no verified recent personal content"], omitted)
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) > MAX_OUTPUT_CHARS:
        return _pack("error", [], ["output budget exceeded"], omitted)
    return result


def _main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--session-id", required=True)
    args = parser.parse_args()
    result = select_recent_content(args.root, args.session_id)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result["status"] in {"ok", "empty", "disabled"} else 2


if __name__ == "__main__":
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="strict")
    raise SystemExit(_main())
