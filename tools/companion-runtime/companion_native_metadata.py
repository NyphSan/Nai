"""Bounded, read-only extraction of native rollout metadata for one thread."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import time
from datetime import datetime, timedelta, timezone

MAX_NATIVE_METADATA_SOURCE_BYTES = 256 * 1024 * 1024
MAX_NATIVE_METADATA_LINE_BYTES = 16 * 1024 * 1024
MAX_NATIVE_METADATA_PARSE_LINE_BYTES = 2 * 1024 * 1024
MAX_NATIVE_METADATA_SCAN_SECONDS = 2.0
MAX_NATIVE_METADATA_TURNS = 10000
MAX_NATIVE_METADATA_RECORDS = 250000
THREAD_ID_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z")
_IGNORABLE_PREFIX_RE = re.compile(
    rb'^\{"timestamp":"([0-9TZ:+.\-]{1,64})"(?:,"ordinal":(0|[1-9][0-9]{0,18}))?,"type":"(response_item|compacted)","payload":'
)


def _unique_rollout(thread_id: str) -> Path | None:
    if not isinstance(thread_id, str) or not THREAD_ID_RE.fullmatch(thread_id):
        return None
    try:
        codex_root = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".codex"
        if codex_root.is_symlink() or codex_root.resolve(strict=True) != codex_root.absolute():
            return None
        stamp = datetime.fromtimestamp(int(thread_id.replace("-", "")[:12], 16) / 1000, timezone.utc)
        roots = (codex_root / "sessions", codex_root / "archived_sessions")
        files: list[Path] = []
        for root_index, root in enumerate(roots):
            if root.is_symlink() or (root.exists() and root.resolve(strict=True) != root.absolute()):
                return None
            if not root.exists():
                continue
            directories = ([root / (stamp + timedelta(days=offset)).strftime("%Y/%m/%d")
                            for offset in (-1, 0, 1)] if root_index == 0 else [root])
            for directory in directories:
                if directory.is_symlink() or (directory.exists() and directory.resolve(strict=True) != directory.absolute()):
                    return None
                if not directory.exists():
                    continue
                for candidate in directory.glob("rollout-*" + thread_id + ".jsonl"):
                    if (candidate.is_symlink() or not candidate.is_file()
                            or candidate.resolve(strict=True) != candidate.absolute()):
                        return None
                    files.append(candidate)
                    if len(files) > 1:
                        return None
        if len(files) != 1:
            return None
        info = files[0].stat()
        if info.st_size <= 0 or info.st_size > MAX_NATIVE_METADATA_SOURCE_BYTES:
            return None
        return files[0]
    except (OSError, ValueError, OverflowError):
        return None


def _load_bounded_line(stream, first: bytes, *, deadline: float, cpu_started: float,
                       read_bytes: int) -> tuple[dict | None, int, bool]:
    """Parse a small record or drain a recognized non-metadata JSONL envelope."""
    prefix = first
    if b"\n" not in prefix:
        match = _IGNORABLE_PREFIX_RE.match(prefix)
        if match is not None:
            try:
                timestamp = datetime.fromisoformat(match.group(1).decode("ascii").replace("Z", "+00:00"))
                ordinal = int(match.group(2)) if match.group(2) is not None else None
            except (UnicodeError, ValueError):
                raise ValueError("oversized_prefix_invalid")
            if (timestamp.tzinfo is None or (ordinal is not None and ordinal > 2**63 - 1)):
                raise ValueError("oversized_prefix_invalid")
            # Skip only a canonical JSONL envelope whose timestamp/optional
            # ordinal/type/payload order proves it cannot contain lifecycle or
            # token metadata. Drain in bounded chunks through the newline.
            remaining = MAX_NATIVE_METADATA_LINE_BYTES - len(prefix)
            last_non_ws = prefix.rstrip()
            while remaining > 0:
                chunk = stream.readline(min(64 * 1024, remaining + 1))
                if not chunk:
                    raise ValueError("truncated_oversized_record")
                read_bytes += len(chunk)
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError("oversized_record_limit")
                if b"\n" in chunk:
                    line, _newline, tail = chunk.partition(b"\n")
                    if tail or not line.strip() or line.rstrip()[-1:] != b"}":
                        raise ValueError("oversized_record_terminator")
                    last_non_ws = line.rstrip()[-1:]
                    break
                if chunk.strip():
                    last_non_ws = chunk.rstrip()[-1:]
                if time.monotonic() > deadline or time.process_time() - cpu_started > MAX_NATIVE_METADATA_SCAN_SECONDS:
                    raise TimeoutError("scan_deadline")
            else:
                raise ValueError("oversized_record_limit")
            if last_non_ws != b"}":
                raise ValueError("oversized_record_terminator")
            return None, read_bytes, True

    if b"\n" not in prefix:
        if len(prefix) >= MAX_NATIVE_METADATA_PARSE_LINE_BYTES:
            raise ValueError("metadata_record_limit")
        rest = stream.readline(MAX_NATIVE_METADATA_PARSE_LINE_BYTES + 1 - len(prefix))
        prefix += rest
        read_bytes += len(rest)
    if len(prefix) > MAX_NATIVE_METADATA_PARSE_LINE_BYTES or not prefix.endswith(b"\n"):
        raise ValueError("metadata_record_limit")
    value = json.loads(prefix.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("record_shape")
    return value, read_bytes, False


def read_native_metadata(thread_id: str) -> dict | None:
    """Return only lifecycle, compaction and latest token-count metadata.

    A missing/ambiguous/bad source returns None. Oversized records are only
    skipped when a canonical bounded timestamp/ordinal/type/payload prefix
    identifies response_item or compacted and the complete bounded line ends
    as a closed JSON object. All metadata rows remain capped at 2 MiB. Total
    IO, wall time, CPU time, line size, record count and lifecycle state are
    bounded.
    """
    path = _unique_rollout(thread_id)
    if path is None:
        return None
    try:
        initial = path.stat()
        if not initial.st_size or initial.st_size > MAX_NATIVE_METADATA_SOURCE_BYTES:
            return None
        deadline = time.monotonic() + MAX_NATIVE_METADATA_SCAN_SECONDS
        cpu_started = time.process_time()
        read_bytes = records = 0
        bound = False
        metadata_seen = False
        opened: set[str] = set()
        finished: set[str] = set()
        compaction_seen = False
        latest_usage = None
        with path.open("rb") as stream:
            while True:
                first = stream.readline(256)
                if not first:
                    break
                read_bytes += len(first)
                records += 1
                if (records > MAX_NATIVE_METADATA_RECORDS
                        or read_bytes > MAX_NATIVE_METADATA_SOURCE_BYTES
                        or time.monotonic() > deadline
                        or time.process_time() - cpu_started > MAX_NATIVE_METADATA_SCAN_SECONDS):
                    return None
                value, read_bytes, skipped = _load_bounded_line(stream, first, deadline=deadline,
                    cpu_started=cpu_started, read_bytes=read_bytes)
                if (read_bytes > MAX_NATIVE_METADATA_SOURCE_BYTES or time.monotonic() > deadline
                        or time.process_time() - cpu_started > MAX_NATIVE_METADATA_SCAN_SECONDS):
                    return None
                if skipped:
                    continue
                payload = value.get("payload", {})
                if not isinstance(payload, dict):
                    return None
                record_type = value.get("type")
                if record_type == "session_meta":
                    if metadata_seen or payload.get("id") != thread_id:
                        return None
                    metadata_seen = bound = True
                    continue
                if record_type != "event_msg":
                    continue
                event_type = payload.get("type")
                if event_type == "token_count":
                    info = payload.get("info")
                    usage = info.get("last_token_usage") if isinstance(info, dict) else None
                    input_tokens = usage.get("input_tokens") if isinstance(usage, dict) else None
                    total_tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
                    window = info.get("model_context_window") if isinstance(info, dict) else None
                    if (type(input_tokens) is int and input_tokens >= 0
                            and type(total_tokens) is int and total_tokens >= 0
                            and type(window) is int and window > 0
                            and (input_tokens > 0 or total_tokens > 0)):
                        latest_usage = {"input_tokens": input_tokens, "model_context_window": window}
                        if input_tokens == 0 and total_tokens > 0:
                            latest_usage["total_tokens"] = total_tokens
                elif event_type == "item.completed" and payload.get("item_type") == "context_compaction":
                    compaction_seen = True
                elif event_type in {"task_started", "task_complete", "turn_aborted"}:
                    turn = payload.get("turn_id")
                    if not isinstance(turn, str) or not turn or len(turn) > 256:
                        return None
                    if event_type == "task_started":
                        if turn in opened or turn in finished:
                            return None
                        opened.add(turn)
                        if len(opened) + len(finished) > MAX_NATIVE_METADATA_TURNS:
                            return None
                    else:
                        if turn not in opened:
                            return None
                        opened.remove(turn)
                        finished.add(turn)
        after = path.stat()
        if (not bound or after.st_size != initial.st_size or after.st_mtime_ns != initial.st_mtime_ns
                or time.monotonic() > deadline
                or time.process_time() - cpu_started > MAX_NATIVE_METADATA_SCAN_SECONDS):
            return None
        return {"usage": latest_usage, "opened_turns": frozenset(opened),
                "finished_turns": frozenset(finished), "context_compaction": compaction_seen,
                "bound": True}
    except (OSError, ValueError, TypeError, OverflowError, TimeoutError, RecursionError):
        return None
