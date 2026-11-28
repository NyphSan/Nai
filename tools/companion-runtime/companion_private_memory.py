#!/usr/bin/env python3
"""Narrow read-only checks for private-worker memory receipts."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

RECALL_PATH = Path(__file__).resolve().with_name("companion_recall.py")

def _load_catalog() -> Any:
    catalog_path = Path(__file__).resolve().with_name("companion_memory_catalog.py")
    spec = importlib.util.spec_from_file_location("_private_memory_catalog", catalog_path)
    if spec is None or spec.loader is None:
        raise MemoryCheckError("catalog unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MemoryCheckError(Exception):
    pass


def _load_recall() -> Any:
    spec = importlib.util.spec_from_file_location("_private_memory_recall", RECALL_PATH)
    if spec is None or spec.loader is None:
        raise MemoryCheckError("reader unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _records(config: dict[str, Any], thread_id: str, allowed_root: str | Path | None = None, *,
             runtime_root: str | Path | None = None) -> tuple[list[dict[str, Any]], set[str], dict[str, dict[str, Any]], set[str]]:
    recall = _load_recall()
    notes = config.get("memory_notes", [])
    if not isinstance(notes, list):
        raise MemoryCheckError("whitelist invalid")
    root = Path(allowed_root) if allowed_root is not None else recall.DEFAULT_ALLOWED_MEMORY_ROOT
    try:
        probe = Path(root.anchor)
        for part in root.parts[1:]:
            probe = probe / part
            if probe.is_symlink():
                raise OSError("symlink in allowed root")
        root = root.resolve(strict=True)
        if not root.is_dir():
            raise OSError
    except OSError as exc:
        raise MemoryCheckError("memory root unavailable") from exc
    by_id: dict[str, dict[str, Any]] = {}
    conflicts: set[str] = set()
    declared_supersedes: set[str] = set()
    catalog = None
    catalog_reader = None
    known_catalog_paths: set[str] = set()
    if runtime_root is not None:
        try:
            catalog_reader = _load_catalog()
            catalog = catalog_reader.read_catalog(runtime_root, thread_id, allowed_root=root)
        except Exception as exc:
            raise MemoryCheckError("catalog unavailable") from exc
        if catalog["status"] == "ready":
            known_catalog_paths = catalog["known_paths"]
            if catalog["errors"]:
                raise MemoryCheckError("catalog source unavailable or changed")
        elif catalog["status"] != "uninitialized":
            raise MemoryCheckError("catalog unavailable")
    seen = 0
    for value in notes:
        if isinstance(value, str) and os.path.normcase(os.path.abspath(value)) in known_catalog_paths:
            continue
        path = recall._safe_path(value, root)
        if path is None:
            raise MemoryCheckError("whitelisted note unavailable")
        raw_records, problem = recall._read_file(path)
        if problem:
            raise MemoryCheckError("whitelisted note invalid")
        for raw in raw_records or []:
            seen += 1
            record, problem = recall._validate_record(raw, thread_id)
            if problem == "foreign scope":
                continue
            if problem or record is None:
                raise MemoryCheckError("whitelisted record invalid")
            declared_supersedes.update(record["supersedes"])
            existing = by_id.get(record["id"])
            comparable = {k: v for k, v in record.items() if k != "_time"}
            if existing is not None:
                old = {k: v for k, v in existing.items() if k != "_time"}
                if old != comparable:
                    conflicts.add(record["id"])
                    by_id.pop(record["id"], None)
                continue
            if record["id"] not in conflicts:
                by_id[record["id"]] = record
    catalog_retired: set[str] = set()
    if catalog is not None:
        if catalog["status"] == "ready":
            conflicts.update(catalog["conflicts"])
            declared_supersedes.update(catalog["declared_supersedes"])
            catalog_retired.update(catalog["retired_ids"])
            for raw in catalog["records"]:
                record, problem = recall._validate_record(raw, thread_id)
                if problem or record is None:
                    raise MemoryCheckError("catalog record invalid")
                existing = by_id.get(record["id"])
                comparable = {k: v for k, v in record.items() if k != "_time"}
                if existing is not None:
                    old = {k: v for k, v in existing.items() if k != "_time"}
                    if old != comparable:
                        conflicts.add(record["id"])
                        by_id.pop(record["id"], None)
                    continue
                if record["id"] not in conflicts:
                    by_id[record["id"]] = record
        elif catalog["status"] != "uninitialized":
            raise MemoryCheckError("catalog unavailable")
    superseded = set(declared_supersedes)
    retired = set()
    for record in by_id.values():
        superseded.update(record["supersedes"])
        if record["status"] == "retired":
            retired.add(record["id"])
    retired.update(catalog_retired)
    hidden = superseded | retired | conflicts
    forgotten = (catalog or {}).get("forgotten_qq_sources")
    if forgotten and catalog_reader:
        by_id = {key: record for key, record in by_id.items()
                 if not catalog_reader.matches_owner_qq_source(record, forgotten)}
    active = [r for r in by_id.values() if r["status"] == "active" and r["id"] not in hidden]
    return active, conflicts, by_id, hidden


def _load_config(root: Path, thread_id: str) -> dict[str, Any]:
    try:
        config_path = root / "config.json"
        if config_path.is_symlink() or not config_path.is_file() or config_path.stat().st_size > 65536:
            raise OSError
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise MemoryCheckError("config unavailable") from exc
    if not isinstance(config, dict) or config.get("thread_id") != thread_id:
        raise MemoryCheckError("foreign")
    return config


def resolve_correction(root: str | Path, thread_id: str, exact_summary: str, *, allowed_root: str | Path | None = None) -> dict[str, Any]:
    runtime_root = Path(root).resolve(strict=True)
    config = _load_config(runtime_root, thread_id)
    records, conflicts, by_id, hidden = _records(config, thread_id, allowed_root, runtime_root=runtime_root)
    prefixes = ("master明确告诉我：", "master明确表达偏好：", "master明确表示偏好：",
                "master明确表达兴趣：", "master明确表示兴趣：")
    # Count all active exact sentence matches before filtering by ownership.
    # A matching assistant-observed record makes the source ambiguous too.
    all_matching = [r for r in by_id.values() if r["id"] not in hidden and r["status"] == "active"
                    and (r["summary"] == exact_summary or any(
                        r["summary"].startswith(prefix) and r["summary"][len(prefix):] == exact_summary
                        for prefix in prefixes
                    ))]
    if len(all_matching) > 1:
        return {"status": "ambiguous"}
    matches = all_matching
    # Corrections can change only a master-authored preference or a record
    # previously captured by this QQ private entry. They cannot rewrite
    # assistant-observed personal experience or exploration history.
    matches = [r for r in matches if (
        r["kind"] == "preference" and (
            any(ref.startswith("qq-message-id:") for ref in r["source_refs"])
            or r["summary"].startswith(("master明确表达偏好：", "master明确表示偏好："))
        )
    ) or (
        r["kind"] in {"shared_experience", "interest"}
        and any(ref.startswith("qq-message-id:") for ref in r["source_refs"])
    )]
    if len(matches) == 1:
        record = matches[0]
        return {"status": "unique", "id": record["id"], "kind": record["kind"],
                "summary": record["summary"], "tags": list(record["tags"])}
    if len(matches) > 1:
        return {"status": "ambiguous"}
    if all_matching:
        return {"status": "ineligible"}
    return {"status": "not_found"}


def lookup_record(root: str | Path, thread_id: str, record_id: str, source_ref: str, *, allowed_root: str | Path | None = None) -> dict[str, Any]:
    runtime_root = Path(root).resolve(strict=True)
    config = _load_config(runtime_root, thread_id)
    _, conflicts, by_id, hidden = _records(config, thread_id, allowed_root, runtime_root=runtime_root)
    if record_id in conflicts:
        return {"status": "conflict"}
    record = by_id.get(record_id)
    if record is None or source_ref not in record["source_refs"]:
        return {"status": "not_found"}
    return {
        "status": "superseded" if record_id in hidden or record["status"] != "active" else "found",
        "id": record_id, "kind": record["kind"], "summary": record["summary"],
        "source_ref": source_ref, "supersedes": list(record["supersedes"]), "tags": list(record["tags"]),
    }


def verify_record(root: str | Path, thread_id: str, record_id: str, expected_summary: str, source_ref: str, supersedes_id: str | None = None, *, allowed_root: str | Path | None = None) -> dict[str, Any]:
    runtime_root = Path(root).resolve(strict=True)
    config = _load_config(runtime_root, thread_id)
    records, _, _, _ = _records(config, thread_id, allowed_root, runtime_root=runtime_root)
    found = [r for r in records if r["id"] == record_id]
    if len(found) != 1:
        return {"status": "not_read_back"}
    record = found[0]
    if record["summary"] != expected_summary or source_ref not in record["source_refs"]:
        return {"status": "mismatch"}
    if supersedes_id is not None and supersedes_id not in record["supersedes"]:
        return {"status": "mismatch"}
    return {"status": "read_back", "id": record_id, "kind": record["kind"], "summary": record["summary"]}


def _main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--session-id", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    correction = sub.add_parser("resolve-correction")
    correction.add_argument("--summary", required=True)
    verify = sub.add_parser("verify-record")
    verify.add_argument("--record-id", required=True)
    verify.add_argument("--summary", required=True)
    verify.add_argument("--source-ref", required=True)
    verify.add_argument("--supersedes-id")
    lookup = sub.add_parser("lookup-record")
    lookup.add_argument("--record-id", required=True)
    lookup.add_argument("--source-ref", required=True)
    args = parser.parse_args()
    try:
        if args.command == "resolve-correction":
            result = resolve_correction(args.root, args.session_id, args.summary)
        elif args.command == "verify-record":
            result = verify_record(args.root, args.session_id, args.record_id, args.summary, args.source_ref, args.supersedes_id)
        else:
            result = lookup_record(args.root, args.session_id, args.record_id, args.source_ref)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except MemoryCheckError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}))
        return 2
    except Exception:
        print(json.dumps({"status": "error", "error": "memory check unavailable"}))
        return 2


if __name__ == "__main__":
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="strict")
    raise SystemExit(_main())
