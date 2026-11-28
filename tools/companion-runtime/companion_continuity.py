"""Read-only, source-backed continuation candidates for the fixed companion thread."""
from __future__ import annotations

import hashlib
import argparse
import importlib.util
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

VERSION = "0.1.0"
SCHEMA = "companion-continuity-v1"
THREAD_ID = "d3d12778-982b-54a0-87e8-42c0ee60fdd8"
PROJECT_ROOT = Path("C:/dev/Nai").resolve()
CORE_PATH = PROJECT_ROOT / "tools/companion-runtime/companion_persona_core.py"
MAX_OUTPUT_CHARS = 2200
MAX_SOURCE_BYTES = 256_000
MAX_SELECTED_RECORDS = 2
MAX_REFS_PER_RECORD = 8
MAX_RESOLVED_IDS_PER_SOURCE = 32
_CANDIDATE_FIELDS = ("open_question", "judgment_update")


class ContinuityError(Exception):
    """Safe continuity lookup failure without source text or paths."""


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ContinuityError("source unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_dependencies() -> tuple[Any, Any]:
    core = _load_module("_continuity_persona_core", CORE_PATH)
    recent = _load_module("_continuity_recent_content", core.RECENT_SOURCE)
    return core, recent


def _refused(reason: str) -> dict[str, Any]:
    return {"status": "refused", "schema": SCHEMA, "version": VERSION,
            "thread_id": THREAD_ID, "candidates": [], "resolved": [], "omitted": [], "error": reason}


def _unavailable(reason: str, *, omitted: list[dict[str, str]] | None = None) -> dict[str, Any]:
    return {"status": "unavailable", "schema": SCHEMA, "version": VERSION,
            "thread_id": THREAD_ID, "candidates": [], "resolved": [], "omitted": omitted or [], "error": reason}


def _parse_occurred_at(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return value


def _parse_order_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _read_verified_json(source_ref: str, recent: Any, experiences_root: Path) -> tuple[dict[str, Any] | None, str | None, str | None]:
    verified, _reason = recent._verify_source(source_ref, experiences_root)
    if not isinstance(verified, str):
        return None, None, "source_unverified"
    path = Path(verified)
    if path.suffix.lower() != ".json":
        return None, None, "source_format_unsupported"
    try:
        before = path.stat()
        if not path.is_file() or before.st_size > MAX_SOURCE_BYTES:
            return None, None, "source_unavailable"
        raw = path.read_bytes()
        after = path.stat()
        verified_after, _reason_after = recent._verify_source(source_ref, experiences_root)
        if not isinstance(verified_after, str):
            return None, None, "source_changed"
        unchanged = (before.st_size == after.st_size == len(raw)
                     and before.st_mtime_ns == after.st_mtime_ns
                     and os.path.normcase(str(Path(verified_after).resolve(strict=True)))
                         == os.path.normcase(str(path.resolve(strict=True))))
        if not unchanged:
            return None, None, "source_changed"
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            return None, None, "source_invalid"
        return value, hashlib.sha256(raw).hexdigest(), None
    except Exception:
        return None, None, "source_unavailable"


def _assemble_candidates(core: Any, recent: Any) -> dict[str, Any]:
    """Assemble with caller-bound modules so scoped Temp seams remain intact."""
    try:
        if getattr(core, "THREAD_ID", None) != THREAD_ID:
            return _refused("scope mismatch")
        core._validate_profile()
        profile_root = core.PROFILE_ROOT
        experiences_value = (getattr(core, "_TEST_EXPERIENCES_ROOT", None)
                             or recent._project_experiences_root())
        experiences_root = recent._safe_existing_root(experiences_value)
        if experiences_root is None:
            return _unavailable("experience source root unavailable")

        recent_kwargs: dict[str, Any] = {}
        allowed_root = getattr(core, "_TEST_ALLOWED_MEMORY_ROOT", None)
        test_experiences_root = getattr(core, "_TEST_EXPERIENCES_ROOT", None)
        if allowed_root is not None:
            recent_kwargs["allowed_memory_root"] = allowed_root
        if test_experiences_root is not None:
            recent_kwargs["experiences_root"] = test_experiences_root
        selected = recent.select_recent_content(profile_root, THREAD_ID, **recent_kwargs)
        if not isinstance(selected, dict) or not isinstance(selected.get("selected"), list):
            return _unavailable("recent source result invalid")
        status = selected.get("status")
        if status in {"error", "unavailable", "disabled", "refused"}:
            return _unavailable("recent source unavailable")
        if status not in {"ok", "empty"}:
            return _unavailable("recent source status invalid")

        rows = selected["selected"]
        if len(rows) > MAX_SELECTED_RECORDS:
            return _unavailable("recent source result exceeded selector limit")
        omitted_counts: dict[str, int] = {}

        def omit(reason: str, count: int = 1) -> None:
            omitted_counts[reason] = omitted_counts.get(reason, 0) + max(1, count)

        def omitted_rows() -> list[dict[str, Any]]:
            return [{"reason": reason, "count": count} for reason, count in sorted(omitted_counts.items())]

        warnings = selected.get("errors", [])
        if not isinstance(warnings, list) or any(not isinstance(item, str) for item in warnings):
            return _unavailable("recent source diagnostics invalid")
        selector_omitted = selected.get("omitted", [])
        if not isinstance(selector_omitted, list):
            return _unavailable("recent source diagnostics invalid")
        if selector_omitted:
            omit("recent_selector_omitted", len(selector_omitted))

        source_facts: list[dict[str, Any]] = []
        for record in rows:
            if not isinstance(record, dict):
                omit("record_invalid")
                continue
            record_id = record.get("id")
            kind = record.get("kind")
            refs = record.get("source_refs")
            if (not isinstance(record_id, str) or not record_id.strip()
                    or kind not in {"interest", "personal_experience"}
                    or not isinstance(refs, list) or not refs
                    or any(not isinstance(ref, str) or not ref.strip() for ref in refs)):
                omit("record_or_source_invalid")
                continue
            if len(refs) > MAX_REFS_PER_RECORD:
                omit("source_reference_limit")
                continue
            for source_ref in refs:
                source, source_hash, error = _read_verified_json(source_ref, recent, experiences_root)
                if error:
                    omit(error)
                    continue
                assert source is not None and source_hash is not None
                occurred_at = _parse_occurred_at(source.get("occurred_at"))
                if occurred_at is None:
                    omit("source_time_missing")
                    continue
                source_facts.append({
                    "record_id": record_id,
                    "record_kind": kind,
                    "source_ref": source_ref,
                    "source_sha256": source_hash,
                    "occurred_at": occurred_at,
                    "order_time": _parse_order_time(occurred_at),
                    "source": source,
                })

        all_candidates: list[dict[str, str]] = []
        candidate_times: dict[str, datetime | None] = {}
        resolution_intents: list[dict[str, Any]] = []
        seen_candidate_ids: set[str] = set()
        for fact in source_facts:
            record_id = fact["record_id"]
            source_ref = fact["source_ref"]
            source = fact["source"]
            occurred_at = fact["occurred_at"]
            source_hash = fact["source_sha256"]
            for field in _CANDIDATE_FIELDS:
                text = source.get(field)
                if text is None or text == "":
                    continue
                if not isinstance(text, str) or not text.strip():
                    omit("candidate_field_invalid")
                    continue
                stable_value = json.dumps([THREAD_ID, record_id, source_ref, field,
                                           " ".join(text.split())], ensure_ascii=False, separators=(",", ":"))
                candidate_id = hashlib.sha256(stable_value.encode("utf-8")).hexdigest()
                if candidate_id in seen_candidate_ids:
                    continue
                seen_candidate_ids.add(candidate_id)
                all_candidates.append({
                    "candidate_id": candidate_id,
                    "record_id": record_id,
                    "field": field,
                    "source_ref": source_ref,
                    "source_sha256": source_hash,
                    "occurred_at": occurred_at,
                    "text": text,
                })
                candidate_times[candidate_id] = fact["order_time"]

            if "resolved_candidate_ids" not in source:
                continue
            target_ids = source.get("resolved_candidate_ids")
            if (not isinstance(target_ids, list) or len(target_ids) > MAX_RESOLVED_IDS_PER_SOURCE
                    or any(not isinstance(value, str) or re.fullmatch(r"[0-9a-fA-F]{64}", value) is None
                           for value in target_ids)):
                omit("resolved_ids_invalid")
                continue
            if target_ids and fact["order_time"] is None:
                omit("resolution_time_invalid", len(target_ids))
                continue
            for candidate_id in dict.fromkeys(target_ids):
                resolution_intents.append({
                    "candidate_id": candidate_id,
                    "resolution_record_id": record_id,
                    "resolution_source_ref": source_ref,
                    "resolution_source_sha256": source_hash,
                    "resolved_occurred_at": occurred_at,
                    "order_time": fact["order_time"],
                })

        candidate_by_id = {candidate["candidate_id"]: candidate for candidate in all_candidates}
        valid_resolutions: dict[str, dict[str, str]] = {}
        for intent in sorted(resolution_intents, key=lambda item: (
                item["order_time"], item["resolution_record_id"], item["resolution_source_ref"])):
            candidate_id = intent["candidate_id"]
            candidate = candidate_by_id.get(candidate_id)
            if candidate is None:
                omit("resolution_target_not_in_current_scope")
                continue
            if candidate["field"] != "open_question":
                omit("resolution_target_not_open_question")
                continue
            if (candidate["record_id"] == intent["resolution_record_id"]
                    or candidate["source_ref"] == intent["resolution_source_ref"]):
                omit("resolution_source_same_record")
                continue
            candidate_time = candidate_times.get(candidate_id)
            resolution_time = intent["order_time"]
            if candidate_time is None or resolution_time is None:
                omit("resolution_time_invalid")
                continue
            if resolution_time < candidate_time:
                omit("resolution_source_older_than_candidate")
                continue
            if candidate_id in valid_resolutions:
                omit("duplicate_resolution_declaration")
                continue
            valid_resolutions[candidate_id] = {
                "candidate_id": candidate_id,
                "candidate_record_id": candidate["record_id"],
                "candidate_source_ref": candidate["source_ref"],
                "candidate_source_sha256": candidate["source_sha256"],
                "resolution_record_id": intent["resolution_record_id"],
                "resolution_source_ref": intent["resolution_source_ref"],
                "resolution_source_sha256": intent["resolution_source_sha256"],
                "resolved_occurred_at": intent["resolved_occurred_at"],
            }

        if warnings:
            omit("recent_selector_warning", len(warnings))

        candidates: list[dict[str, str]] = []
        resolved: list[dict[str, str]] = []

        def status_for(cand: list[Any], closed: list[Any]) -> str:
            if omitted_counts:
                return "partial" if cand or closed else "unavailable"
            return "ok" if cand or closed else "empty"

        def output(cand: list[Any], closed: list[Any]) -> dict[str, Any]:
            return {
                "status": status_for(cand, closed), "schema": SCHEMA, "version": VERSION,
                "thread_id": THREAD_ID, "candidates": cand, "resolved": closed,
                "omitted": omitted_rows(),
                "provenance": "only verified own experience source originals; no inference or confidence update",
            }

        for candidate in all_candidates:
            candidate_id = candidate["candidate_id"]
            closure = valid_resolutions.get(candidate_id) if candidate["field"] == "open_question" else None
            if closure is not None:
                trial_closed = [*resolved, closure]
                if len(json.dumps(output(candidates, trial_closed), ensure_ascii=False,
                                  separators=(",", ":"))) <= MAX_OUTPUT_CHARS:
                    resolved.append(closure)
                    continue
                omit("resolution_metadata_budget_omitted")
            trial_candidates = [*candidates, candidate]
            if len(json.dumps(output(trial_candidates, resolved), ensure_ascii=False,
                              separators=(",", ":"))) <= MAX_OUTPUT_CHARS:
                candidates.append(candidate)
            else:
                omit("budget_record_omitted")

        result = output(candidates, resolved)
        if not candidates and not resolved and omitted_counts:
            return _unavailable("no verified continuation candidate", omitted=omitted_rows())
        if len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) > MAX_OUTPUT_CHARS:
            return _unavailable("continuity candidate output budget exceeded", omitted=omitted_rows())
        return result
    except Exception:
        return _unavailable("continuity sources unavailable")


def read_continuity_candidates(*, session_id: str = THREAD_ID) -> dict[str, Any]:
    """Return only verified own open questions/judgment updates from recent source artifacts.

    Repeated calls are deterministic reads. No confidence, repeat count, or
    persistent goal state is created.
    """
    if not isinstance(session_id, str) or session_id != THREAD_ID:
        return _refused("session mismatch")
    try:
        core, recent = _load_dependencies()
        return _assemble_candidates(core, recent)
    except Exception:
        return _unavailable("continuity sources unavailable")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read fixed-thread, source-backed continuation candidates.")
    parser.add_argument("--session-id", required=True)
    args = parser.parse_args(argv)
    result = read_continuity_candidates(session_id=args.session_id)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result.get("status") in {"ok", "partial", "empty"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
