#!/usr/bin/env python3
"""Publish a validated, caller-authored companion memory note and bind it to one thread."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator


MEMORY_ROOT = Path("C:/Users/LocalUser/.codex/memories/extensions/ad_hoc/notes")
HELPER_PATH = Path(__file__).resolve().with_name("companion_recall.py")
MAX_RECORDS_PER_PUBLISH = 8
MAX_INPUT_BYTES = 64 * 1024
LOCK_TIMEOUT_SECONDS = 10.0
LOCK_NAME = ".companion-journal.lock"
NOTE_NAME_RE = re.compile(r"^(\d{8}-\d{4})-ruoye-([a-z0-9]+(?:-[a-z0-9]+)*)\.md$")
JSON_FENCE_RE = re.compile(r"```json\s*\n(.*?)\n```", re.IGNORECASE | re.DOTALL)


class JournalError(Exception):
    """A short, safe-to-report validation or publication error."""


def _load_catalog() -> Any:
    catalog_path = Path(__file__).resolve().with_name("companion_memory_catalog.py")
    spec = importlib.util.spec_from_file_location("_companion_journal_catalog", catalog_path)
    if spec is None or spec.loader is None:
        raise JournalError("memory catalog unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_helper() -> Any:
    try:
        spec = importlib.util.spec_from_file_location("_companion_recall_journal", HELPER_PATH)
        if spec is None or spec.loader is None:
            raise JournalError("memory validator unavailable")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if not callable(getattr(module, "_validate_record", None)):
            raise JournalError("memory validator unavailable")
        return module
    except JournalError:
        raise
    except Exception as exc:
        raise JournalError("memory validator unavailable") from exc


def _load_validator() -> Any:
    return _load_helper()._validate_record


def _reader_max_bytes() -> int:
    value = getattr(_load_helper(), "MAX_FILE_BYTES", None)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise JournalError("memory reader limit unavailable")
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def _normalize_records(raw_records: Any, thread_id: str) -> list[dict[str, Any]]:
    if not isinstance(raw_records, list) or not 1 <= len(raw_records) <= MAX_RECORDS_PER_PUBLISH:
        raise JournalError("records count invalid")
    validator = _load_validator()
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for raw in raw_records:
        record, error = validator(raw, thread_id)
        if error or record is None:
            raise JournalError("record validation failed")
        if record["id"] in seen_ids:
            raise JournalError("duplicate record id")
        seen_ids.add(record["id"])
        normalized.append({
            "id": record["id"],
            "scope": record["scope"],
            "kind": record["kind"],
            "status": record["status"],
            "summary": record["summary"],
            "occurred_at": record["occurred_at"],
            "source_refs": record["source_refs"],
            "tags": record["tags"],
            "importance": record["importance"],
            "supersedes": record["supersedes"],
        })
    return normalized


def _read_input(root: Path, input_path: str, thread_id: str) -> dict[str, Any]:
    candidate = Path(input_path)
    if any(part == ".." for part in candidate.parts):
        raise JournalError("input path invalid")
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        lexical = candidate.absolute().relative_to(root)
        if not lexical.parts or lexical.parts[0].casefold() not in {"staging", "experiences"}:
            raise JournalError("input path invalid")
        if lexical.suffix.lower() != ".json":
            raise JournalError("input path invalid")
        probe = root
        for part in lexical.parts:
            probe = probe / part
            if probe.is_symlink():
                raise JournalError("input path invalid")
        resolved = candidate.resolve(strict=True)
        relative = resolved.relative_to(root)
        if not relative.parts or relative.parts[0].casefold() not in {"staging", "experiences"}:
            raise JournalError("input path invalid")
        if resolved.suffix.lower() != ".json" or not resolved.is_file():
            raise JournalError("input path invalid")
        if resolved.stat().st_size > MAX_INPUT_BYTES:
            raise JournalError("input too large")
        payload = resolved.read_text(encoding="utf-8")
        document = json.loads(payload)
    except JournalError:
        raise
    except Exception as exc:
        raise JournalError("input unavailable or invalid") from exc
    if not isinstance(document, dict) or document.get("schema") != "companion-memory-update-v1":
        raise JournalError("input schema invalid")
    records = _normalize_records(document.get("records"), thread_id)
    return {"schema": "companion-memory-update-v1", "records": records}


def _validated_note_name(note_name: str) -> str:
    if not isinstance(note_name, str) or Path(note_name).name != note_name or "\\" in note_name or "/" in note_name:
        raise JournalError("note name invalid")
    match = NOTE_NAME_RE.fullmatch(note_name)
    if not match:
        raise JournalError("note name invalid")
    try:
        datetime.strptime(match.group(1), "%Y%m%d-%H%M")
    except ValueError as exc:
        raise JournalError("note name invalid") from exc
    return note_name


def _note_text(document: dict[str, Any]) -> str:
    return (
        "# 若叶睦记忆更新\n\n"
        "由调用者提供的结构化记录；来源与事实仍以引用出处为准。\n\n"
        "```json\n"
        + _canonical_json(document)
        + "```\n"
    )


def _document_from_note(path: Path, max_file_bytes: int) -> dict[str, Any] | None:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > max_file_bytes:
            return None
        text = path.read_text(encoding="utf-8")
        blocks = JSON_FENCE_RE.findall(text)
        if len(blocks) != 1:
            return None
        value = json.loads(blocks[0])
        if not isinstance(value, dict) or value.get("schema") != "companion-memory-update-v1":
            return None
        return value
    except Exception:
        return None


def _install_note(note_path: Path, document: dict[str, Any], note_text: str, max_file_bytes: int) -> bool:
    expected = _canonical_json(document)
    if note_path.exists() or note_path.is_symlink():
        existing = _document_from_note(note_path, max_file_bytes)
        if existing is None or _canonical_json(existing) != expected:
            raise JournalError("note name conflict")
        return False

    fd, temporary_name = tempfile.mkstemp(prefix=".companion-journal-", suffix=".tmp", dir=note_path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(note_text)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            # Hard-link publication is atomic and refuses to replace a concurrent destination.
            os.link(temporary, note_path)
            return True
        except FileExistsError:
            existing = _document_from_note(note_path, max_file_bytes)
            if existing is not None and _canonical_json(existing) == expected:
                return False
            raise JournalError("note name conflict")
        except OSError as exc:
            raise JournalError("note publication failed") from exc
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _write_config_atomic(path: Path, config: dict[str, Any]) -> None:
    serialized = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    fd, temporary_name = tempfile.mkstemp(prefix=".companion-config-", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


@contextmanager
def _root_lock(root: Path, timeout: float = LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    path = root / LOCK_NAME
    try:
        if path.is_symlink():
            raise JournalError("publisher lock unavailable")
        handle = open(path, "a+b")
    except OSError as exc:
        raise JournalError("publisher lock unavailable") from exc
    locked = False
    deadline = time.monotonic() + timeout
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        while not locked:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except (BlockingIOError, OSError):
                if time.monotonic() >= deadline:
                    raise JournalError("publisher lock timeout")
                time.sleep(0.05)
        yield
    finally:
        if locked:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def _load_config(root: Path) -> dict[str, Any]:
    try:
        config_path = root / "config.json"
        if config_path.is_symlink():
            raise JournalError("config unavailable")
        value = json.loads(config_path.read_text(encoding="utf-8"))
    except JournalError:
        raise
    except Exception as exc:
        raise JournalError("config unavailable") from exc
    if not isinstance(value, dict):
        raise JournalError("config invalid")
    return value


def _path_key(value: str) -> str:
    return os.path.normcase(os.path.normpath(value))


def _notes_root(path_override: Path | None) -> Path:
    target = path_override if path_override is not None else MEMORY_ROOT
    try:
        target = Path(os.path.abspath(target))
        probe = Path(target.anchor)
        for part in target.parts[1:]:
            probe = probe / part
            if probe.is_symlink():
                raise JournalError("notes root unavailable")
        resolved = target.resolve(strict=True)
        if not resolved.is_dir():
            raise JournalError("notes root unavailable")
        return resolved
    except JournalError:
        raise
    except Exception as exc:
        raise JournalError("notes root unavailable") from exc


def _publish(
    root: Path,
    session_id: str,
    input_path: str,
    note_name: str,
    *,
    notes_root_for_tests: Path | None = None,
) -> dict[str, Any]:
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise JournalError("root unavailable")
    initial_config = _load_config(root)
    if session_id != initial_config.get("thread_id"):
        return {"status": "foreign"}
    if initial_config.get("enabled") is not True:
        raise JournalError("disabled")
    if not isinstance(session_id, str) or not session_id:
        raise JournalError("session id invalid")
    safe_name = _validated_note_name(note_name)
    document = _read_input(root, input_path, session_id)
    max_file_bytes = _reader_max_bytes()
    note_text = _note_text(document)
    if len(note_text.encode("utf-8")) > max_file_bytes:
        raise JournalError("note exceeds recall size limit")
    notes_root = _notes_root(notes_root_for_tests)
    note_path = notes_root / safe_name
    note_path_text = str(note_path)

    with _root_lock(root):
        config = _load_config(root)
        if session_id != config.get("thread_id"):
            return {"status": "foreign"}
        if config.get("enabled") is not True:
            raise JournalError("disabled")
        memory_notes = config.get("memory_notes", [])
        if not isinstance(memory_notes, list):
            raise JournalError("memory note list invalid")
        if any(not isinstance(item, str) for item in memory_notes):
            raise JournalError("memory note list invalid")

        catalog = _load_catalog()
        try:
            catalog.preflight_records(root, session_id, document["records"])
        except Exception as exc:
            raise JournalError(str(exc) if isinstance(exc, catalog.CatalogError) else "memory catalog unavailable") from exc

        created = _install_note(note_path, document, note_text, max_file_bytes)
        expected_note_hash = __import__("hashlib").sha256(note_text.encode("utf-8")).hexdigest()
        try:
            catalog_receipt = catalog.register_published_note(
                root, session_id, note_path_text, allowed_root=notes_root, expected_hash=expected_note_hash)
        except Exception as exc:
            raise JournalError("note saved; catalog binding failed; retry same input and name") from exc

        readback_config = _load_config(root)
        readback_note = _document_from_note(note_path, max_file_bytes)
        if (
            session_id != readback_config.get("thread_id")
            or readback_note is None
            or _canonical_json(readback_note) != _canonical_json(document)
            or not catalog.verify_registered_source(root, session_id, note_path_text,
                catalog_receipt["source_hash"], allowed_root=notes_root)
        ):
            raise JournalError("publication readback failed")
        return {
            "status": "published" if created else "adopted",
            "bound": True,
            "record_count": len(document["records"]),
        }


def _catalog_init(root: Path, session_id: str, *, notes_root_for_tests: Path | None = None) -> dict[str, Any]:
    initial = _load_config(root)
    if session_id != initial.get("thread_id"):
        return {"status": "foreign"}
    if initial.get("enabled") is not True:
        raise JournalError("disabled")
    notes = initial.get("memory_notes", [])
    if not isinstance(notes, list) or any(not isinstance(item, str) for item in notes):
        raise JournalError("memory note list invalid")
    notes_root = _notes_root(notes_root_for_tests)
    with _root_lock(root):
        config = _load_config(root)
        if session_id != config.get("thread_id"):
            return {"status": "foreign"}
        if config.get("enabled") is not True:
            raise JournalError("disabled")
        current_notes = config.get("memory_notes", [])
        if not isinstance(current_notes, list) or any(not isinstance(item, str) for item in current_notes):
            raise JournalError("memory note list invalid")
        catalog = _load_catalog()
        try:
            return catalog.initialize_catalog(root, session_id, current_notes, allowed_root=notes_root)
        except Exception as exc:
            raise JournalError(str(exc) if isinstance(exc, catalog.CatalogError) else "catalog initialization failed") from exc


def _adopt(root: Path, session_id: str, note_path: str, *, notes_root_for_tests: Path | None = None) -> dict[str, Any]:
    initial = _load_config(root)
    if session_id != initial.get("thread_id"):
        return {"status": "foreign"}
    if initial.get("enabled") is not True:
        raise JournalError("disabled")
    notes_root = _notes_root(notes_root_for_tests)
    with _root_lock(root):
        current = _load_config(root)
        if session_id != current.get("thread_id"):
            return {"status": "foreign"}
        if current.get("enabled") is not True:
            raise JournalError("disabled")
        catalog = _load_catalog()
        try:
            return catalog.adopt_note(root, session_id, note_path, allowed_root=notes_root)
        except Exception as exc:
            raise JournalError(str(exc) if isinstance(exc, catalog.CatalogError) else "catalog adoption failed") from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, help="runtime root containing config.json and staging/experiences")
    sub = parser.add_subparsers(dest="command", required=True)
    publish = sub.add_parser("publish")
    publish.add_argument("--session-id", required=True)
    publish.add_argument("--input", required=True)
    publish.add_argument("--note-name", required=True)
    init = sub.add_parser("catalog-init", help="create the thread-bound catalog and adopt only memory_notes")
    init.add_argument("--session-id", required=True)
    adopt = sub.add_parser("adopt", help="explicitly adopt one immutable note into an initialized catalog")
    adopt.add_argument("--session-id", required=True)
    adopt.add_argument("--note-path", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="strict")
    args = _parser().parse_args(argv)
    try:
        root = Path(args.root).resolve(strict=True)
        if not root.is_dir():
            raise JournalError("root unavailable")
        if args.command == "publish":
            result = _publish(root, args.session_id, args.input, args.note_name)
        elif args.command == "catalog-init":
            result = _catalog_init(root, args.session_id)
        else:
            result = _adopt(root, args.session_id, args.note_path)
        if result.get("status") == "foreign":
            print("{}")
        else:
            print(json.dumps(result, ensure_ascii=False))
        return 0
    except JournalError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        return 2
    except Exception:
        print(json.dumps({"status": "error", "error": "publication unavailable"}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
