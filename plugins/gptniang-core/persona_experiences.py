"""Bounded, owner-authorized read-only projection of canonical experiences.

This module deliberately has no server, model, or conversation-scope logic. The
caller must supply its own owner authorization check for every query.
"""

from __future__ import annotations

import base64
import heapq
import importlib.util
import json
import os
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

MAX_DIRECTORY_ENTRIES = 256
MAX_INDEXED_RECORDS = MAX_DIRECTORY_ENTRIES * 2
MAX_PAGE_SIZE = 20
MAX_FIELD_CHARS = 500
MAX_OUTPUT_CHARS = 12000
_CURSOR_PREFIX = "p1:"


def _canonical_roots() -> list[Path]:
    from bridge import PROJECT_ROOT

    project_root = PROJECT_ROOT
    return [
        project_root / "outputs" / "2026-10-27-gpt-companion-roadmap" / "experiences",
        project_root / "outputs" / "2026-10-31-tulpa-removal" / "nai-experience-live-20261107",
    ]


def _load_exploration_helper() -> Any:
    from bridge import PROJECT_ROOT

    project_root = PROJECT_ROOT
    runtime_directory = project_root / "tools" / "companion-runtime"
    if str(runtime_directory) not in sys.path:
        sys.path.insert(0, str(runtime_directory))
    path = project_root / "tools" / "companion-runtime" / "companion_exploration.py"
    module_name = "_persona_experiences_exploration"
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError("experience reader unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


def _safe_root(value: str | Path) -> Path | None:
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


def _encode_cursor(offset: int) -> str:
    value = base64.urlsafe_b64encode(str(offset).encode("ascii")).decode("ascii").rstrip("=")
    return _CURSOR_PREFIX + value


def _decode_cursor(cursor: str | None) -> int | None:
    if cursor is None:
        return 0
    if not isinstance(cursor, str) or not cursor.startswith(_CURSOR_PREFIX):
        return None
    token = cursor[len(_CURSOR_PREFIX):]
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("ascii")
        offset = int(raw)
        return offset if 0 <= offset <= MAX_INDEXED_RECORDS else None
    except (ValueError, UnicodeError):
        return None


def _clip(value: Any, limit: int = MAX_FIELD_CHARS) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    return value[:limit]


def _project_record(record: dict[str, Any]) -> dict[str, Any]:
    occurred = record.get("_occurred_at")
    return {
        "id": record["id"],
        "verification": "verified",
        "occurred_at": occurred.astimezone(timezone.utc).isoformat()
        if isinstance(occurred, datetime) and occurred.tzinfo else None,
        "source_fact_excerpt": _clip(record.get("observed_quote")),
        "feeling_at_time": _clip(record.get("feeling")),
        "follow_up_interest": _clip(record.get("next_interest")),
        "sources": [_clip(item, 1000) for item in record.get("sources", [])
                    if isinstance(item, str)][:8],
    }


def _archive_notes(record_file: Path, record_id: str) -> dict[str, str]:
    if not re.fullmatch(r"\d{4}-\d\d-\d\d-[a-z0-9-]{1,80}", record_id):
        return {}
    try:
        with record_file.open("rb") as stream:
            raw = stream.read(32769)
        archived = json.loads(raw) if len(raw) <= 32768 else None
        if not isinstance(archived, dict) or "schema" in archived:
            return {}
        facts = archived.get("source_facts")
        factual_notes = "\n".join(item for item in facts[:6] if isinstance(item, str)) if isinstance(facts, list) else ""
        return {key: text for key, text in {
            "archived_activity": _clip(archived.get("activity") or archived.get("title")),
            "archived_facts": _clip(factual_notes),
            "archived_reflection": _clip(archived.get("judgment_update") or archived.get("own_observation")),
        }.items() if text}
    except (OSError, ValueError, UnicodeError):
        return {}


def list_owner_experiences(
    *,
    authorize_owner: Callable[[], bool],
    query: str | None = None,
    cursor: str | None = None,
    page_size: int = 10,
) -> dict[str, Any]:
    """List canonical owner experiences or search their projected text.

    ``authorize_owner`` must be the host's real per-request authorization check.
    The canonical roots are fixed in this module so callers cannot widen the
    source scope. Tests replace the root resolver with OS temporary fixtures.
    """
    result: dict[str, Any] = {"status": "empty", "items": [], "next_cursor": None,
                              "errors": []}
    if not callable(authorize_owner):
        return {**result, "status": "denied", "errors": ["owner authorization required"]}
    try:
        if authorize_owner() is not True:
            return {**result, "status": "denied", "errors": ["owner authorization denied"]}
    except Exception:
        return {**result, "status": "denied", "errors": ["owner authorization unavailable"]}

    offset = _decode_cursor(cursor)
    if offset is None:
        return {**result, "status": "invalid", "errors": ["cursor invalid"]}
    if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1:
        return {**result, "status": "invalid", "errors": ["page size invalid"]}
    page_size = min(page_size, MAX_PAGE_SIZE)
    if query is not None and (not isinstance(query, str) or len(query) > 200):
        return {**result, "status": "invalid", "errors": ["query invalid"]}
    terms = query.casefold().strip() if isinstance(query, str) else ""

    try:
        helper = _load_exploration_helper()
        roots = _canonical_roots()
    except Exception:
        return {**result, "status": "unavailable", "errors": ["experience source unavailable"]}

    records: list[dict[str, Any]] = []
    errors: list[str] = []
    seen: set[tuple[str, str]] = set()
    coverage = {"indexed_records": 0, "truncated_roots": 0, "unavailable_roots": 0}
    for root_value in roots:
        safe_root = _safe_root(root_value)
        if safe_root is None:
            coverage["unavailable_roots"] += 1
            continue
        try:
            with os.scandir(safe_root) as entries:
                candidates = heapq.nlargest(MAX_DIRECTORY_ENTRIES + 1,
                    (entry for entry in entries if entry.is_dir(follow_symlinks=False)),
                    key=lambda entry: entry.name)
                if len(candidates) > MAX_DIRECTORY_ENTRIES:
                    coverage["truncated_roots"] += 1
                for entry in candidates[:MAX_DIRECTORY_ENTRIES]:
                    record_file = Path(entry.path) / "EXPERIENCE.json"
                    try:
                        info = record_file.stat(follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode) or info.st_size > 32768:
                            continue
                    except OSError:
                        continue
                    key = (str(safe_root), entry.name)
                    if key in seen:
                        continue
                    seen.add(key)
                    coverage["indexed_records"] += 1
                    try:
                        record = helper._load_prior_record(safe_root, entry.name)
                        item = _project_record(record)
                    except Exception:
                        # Keep a minimal index entry so incompatible/corrupt old
                        # archives are visible without guessing their contents.
                        item = {"id": _clip(entry.name, 128), "verification": "unverifiable",
                                "occurred_at": None, "source_fact_excerpt": "",
                                "feeling_at_time": "", "follow_up_interest": "", "sources": []}
                        item.update(_archive_notes(record_file, entry.name))
                        errors.append("some records are unverifiable")
                    if terms and not any(terms in value.casefold() for value in (
                            item["id"], item["source_fact_excerpt"], item["feeling_at_time"],
                            item["follow_up_interest"], item.get("archived_activity", ""), item.get("archived_facts", ""),
                            item.get("archived_reflection", ""))):
                        continue
                    records.append(item)
        except OSError:
            errors.append("some experience roots are unavailable")
            coverage["unavailable_roots"] += 1

    records.sort(key=lambda item: (item["occurred_at"] or "", item["id"]), reverse=True)
    page = records[offset:offset + page_size]
    encoded = json.dumps(page, ensure_ascii=False, separators=(",", ":"))
    while page and len(encoded) > MAX_OUTPUT_CHARS:
        page.pop()
        encoded = json.dumps(page, ensure_ascii=False, separators=(",", ":"))
    if page:
        result["status"] = "ok"
        result["items"] = page
        if offset + len(page) < len(records):
            result["next_cursor"] = _encode_cursor(offset + len(page))
    if errors:
        result["errors"] = sorted(set(errors))
    result["coverage"] = {**coverage, "matching_records": len(records),
                          "partial": bool(coverage["truncated_roots"] or coverage["unavailable_roots"])}
    return result
