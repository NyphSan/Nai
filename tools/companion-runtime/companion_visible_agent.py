"""Bounded local Codex execution and progress ledger for the companion panel."""
from __future__ import annotations

import argparse
from contextlib import closing, nullcontext
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
import shutil
import uuid
import errno
import stat
from datetime import datetime, timezone, timedelta
from typing import Any

import companion_model as model
import companion_native_metadata as native_metadata
import companion_conversation_session as conversation_session

MAX_NATIVE_SOURCE_BYTES = 64 * 1024 * 1024
MAX_NATIVE_SOURCE_LINE_BYTES = 2 * 1024 * 1024
MAX_NATIVE_SOURCE_SCAN_SECONDS = 2.0
MAX_NATIVE_SOURCE_TURNS = 10000
MAX_CODEX_STATE_BYTES = 512 * 1024 * 1024
MAX_CODEX_STATE_WAL_BYTES = 64 * 1024 * 1024
MAX_CODEX_STATE_SCAN_SECONDS = 0.5
NATIVE_CONTEXT_ROTATE_AT = 52000
NATIVE_CONTEXT_RESERVE = 8000
LEGACY_CHARACTER_TOOLS = {"qq_get_prompt", "qq_reply", "qq_close_conversation", "qq_start_task"}
LEARNING_CHARACTER_TOOLS = LEGACY_CHARACTER_TOOLS | {"qq_memory"}
LOOKUP_CHARACTER_TOOLS = LEARNING_CHARACTER_TOOLS | {"qq_find_stickers"}
COLLECTION_CHARACTER_TOOLS = LOOKUP_CHARACTER_TOOLS | {"qq_collect_sticker"}


def _native_thread_learning_tools_state(thread_id):
    """Return old/current only from the exact rollout's first session_meta line; unknown stays unknown."""
    if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", thread_id or ""):
        return None
    try:
        codex_root = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".codex"
        stamp = datetime.fromtimestamp(int(thread_id.replace("-", "")[:12], 16) / 1000, timezone.utc)
        if codex_root.is_symlink() or codex_root.resolve(strict=True) != codex_root.absolute():
            return None
        roots = (codex_root / "sessions", codex_root / "archived_sessions")
        files = []
        for root_index, root in enumerate(roots):
            if root.is_symlink() or root.exists() and root.resolve(strict=True) != root.absolute():
                return None
            if not root.exists():
                continue
            directories = [root] if root_index else [root / (stamp + timedelta(days=offset)).strftime("%Y/%m/%d") for offset in (-1, 0, 1)]
            for directory in directories:
                if directory.is_symlink() or directory.exists() and directory.resolve(strict=True) != directory.absolute():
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
        if len(files) != 1 or files[0].stat().st_size <= 0 or files[0].stat().st_size > MAX_NATIVE_SOURCE_BYTES:
            return None
        started = time.perf_counter()
        cpu_started = time.process_time()
        with files[0].open("rb") as stream:
            raw = stream.readline(MAX_NATIVE_SOURCE_LINE_BYTES + 1)
        if (not raw or len(raw) > MAX_NATIVE_SOURCE_LINE_BYTES
                or time.perf_counter() - started > MAX_NATIVE_SOURCE_SCAN_SECONDS
                or time.process_time() - cpu_started > MAX_NATIVE_SOURCE_SCAN_SECONDS):
            return None
        value = json.loads(raw.decode("utf-8"))
        payload = value.get("payload") if isinstance(value, dict) else None
        if (not isinstance(value, dict) or value.get("type") != "session_meta" or not isinstance(payload, dict)
                or payload.get("id") != thread_id):
            return None
        tools = payload.get("dynamic_tools")
        if not isinstance(tools, list) or len(tools) > 16:
            return None
        names = []
        for tool in tools:
            if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                return None
            names.append(tool["name"])
        if len(names) != len(set(names)):
            return None
        observed = set(names)
        return "legacy" if len(names) == 4 and observed == LEGACY_CHARACTER_TOOLS else \
            "learning" if (len(names) == 5 and observed == LEARNING_CHARACTER_TOOLS
                           or observed in (LOOKUP_CHARACTER_TOOLS, COLLECTION_CHARACTER_TOOLS)) else None
    except (OSError, sqlite3.Error, ValueError):
        return None


def _native_thread_archived(thread_id):
    """Read only the archive bit for one exact native thread; unknown fails closed."""
    if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", thread_id or ""):
        return None
    try:
        codex_root = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".codex"
        database = codex_root / "state_5.sqlite"
        if (codex_root.is_symlink() or codex_root.resolve(strict=True) != codex_root.absolute()
                or database.is_symlink() or not database.is_file()
                or database.resolve(strict=True) != database.absolute()):
            return None
        info = database.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or info.st_size > MAX_CODEX_STATE_BYTES:
            return None
        wal = database.with_name(database.name + "-wal")
        shm = database.with_name(database.name + "-shm")
        for sidecar, limit in ((wal, MAX_CODEX_STATE_WAL_BYTES), (shm, MAX_CODEX_STATE_WAL_BYTES)):
            if sidecar.is_symlink():
                return None
            if sidecar.exists() and (not sidecar.is_file()
                    or sidecar.resolve(strict=True) != sidecar.absolute() or sidecar.stat().st_size > limit):
                return None
        wall_deadline = time.monotonic() + MAX_CODEX_STATE_SCAN_SECONDS
        cpu_started = time.process_time()
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            db.execute("PRAGMA query_only=ON")
            db.set_progress_handler(lambda: int(time.monotonic() > wall_deadline
                or time.process_time() - cpu_started > MAX_CODEX_STATE_SCAN_SECONDS), 1000)
            tables = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='threads' LIMIT 1").fetchall()
            if len(tables) != 1:
                return None
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)").fetchall()}
            if not {"id", "archived"}.issubset(columns):
                return None
            rows = db.execute("SELECT archived FROM threads WHERE id=? LIMIT 2", (thread_id,)).fetchall()
            if len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] not in (0, 1):
                return None
            after = database.stat()
            if (after.st_size != info.st_size or after.st_mtime_ns != info.st_mtime_ns
                    or time.monotonic() > wall_deadline):
                return None
            return rows[0][0] == 1
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        return None


def _native_context_usage(thread_id):
    """Read only the latest token-count metadata for one uniquely bound rollout."""
    metadata = native_metadata.read_native_metadata(thread_id)
    return metadata.get("usage") if metadata and metadata.get("bound") is True else None


def _native_context_over_budget(thread_id):
    usage = _native_context_usage(thread_id)
    if not usage:
        return None
    input_tokens = usage.get('input_tokens')
    if type(input_tokens) is not int or input_tokens < 0:
        return None
    # A post-compaction token_count can report input=0 while total remains
    # positive. Treat that as residual pressure instead of an empty context.
    pressure_tokens = input_tokens if input_tokens > 0 else usage.get('total_tokens')
    if type(pressure_tokens) is not int or pressure_tokens <= 0:
        return False
    limit = min(NATIVE_CONTEXT_ROTATE_AT,
                usage['model_context_window'] - NATIVE_CONTEXT_RESERVE)
    if limit <= 0:
        return None
    return pressure_tokens >= limit

def _native_turn_finished(thread_id, turn_id=None):
    """Read complete lifecycle evidence for this exact persisted native thread."""
    metadata = native_metadata.read_native_metadata(thread_id)
    if not metadata or metadata.get("bound") is not True:
        return False
    finished = metadata.get("finished_turns", frozenset())
    opened = metadata.get("opened_turns", frozenset())
    if turn_id is not None:
        return isinstance(turn_id, str) and turn_id in finished
    return bool(finished) and not opened

PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parents[1]
OWNER_SESSION = "d3d12778-982b-54a0-87e8-42c0ee60fdd8"
DEFAULT_PROFILE_ROOT = PROJECT_ROOT / "outputs" / "2026-10-27-gpt-companion-roadmap" / "runtime-data"
VISIBLE_FIXTURE_OUTPUT_ROOT = PROJECT_ROOT / "outputs" / "2026-10-31-tulpa-removal"
FIXTURE_MARKER = ".companion-runtime-test-profile"
NATIVE_CWD = PROJECT_ROOT
MAX_PROMPT_CHARS = 10000
MAX_RUNS = 50
MAX_RESULT_CHARS = 1200
MAX_SECONDS = 120
MAX_ACTIVITY_ROWS = 50
TASK_REF_RE = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
SOURCE_TASK_REF_RE = re.compile(r"^(?:[pn][0-9a-z]{1,24}|task\.[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$")
SAFE_ACTIVITY_STATUSES = {"accepted", "silent", "unknown", "refused", "no_explicit_signal", "cooldown"}
SAFE_REASON_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
SAFE_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$")
NATIVE_THREAD_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SAFE_STAGES = {"silent", "send_accepted", "send_rejected", "send_unknown", "interrupted"}
ACTION_ID_RE = re.compile(r"^act_[0-9a-f]{64}$")
ACTION_KINDS = {"reply", "close", "start_task", "memory"}
ACTION_STATUSES = {"accepted", "unknown", "refused", "silent", "attempting", "queued", "recorded", "ok"}
SAFE_EVENT_TYPES = {"thread.started", "turn.started", "turn.completed", "thread.completed",
                    "item.started", "item.updated", "item.completed", "rate_limits", "error", "execution.failure",
                    "execution.transport_trace"}
TRANSPORT_TRACE_FIELDS = {
    "category": model.SAFE_FAILURE_CATEGORIES | {"none", "internal_error"},
    "cleanup_category": model.SAFE_FAILURE_CATEGORIES | {"none", "internal_error"},
    "phase": {"initialize", "config/read", "thread/start", "thread/resume", "turn/start",
              "turn/wait", "turn/event", "turn/completed", "turn/interrupt"},
    "terminal": {"none", "completed", "non_completed", "error", "action_closed", "timeout", "unknown"},
    "cleanup": {"not_needed", "attempted", "drained", "timeout", "binding_skipped", "error"},
    "cleanup_terminal": {"none", "completed", "interrupted", "failed", "unknown"},
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _pid_alive(pid: Any) -> bool | None:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError as exc:
        if getattr(exc, "winerror", None) in {87, 1168} or exc.errno == errno.ESRCH:
            return False
        return None


def _source_process_gone(pid, ended_at):
    if _pid_alive(pid) is False:return True
    if os.name!='nt':return False
    try:
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
        kernel.OpenProcess.restype=wintypes.HANDLE
        kernel.GetProcessTimes.argtypes=[wintypes.HANDLE]+[ctypes.POINTER(wintypes.FILETIME)]*4
        kernel.GetProcessTimes.restype=wintypes.BOOL
        kernel.CloseHandle.argtypes=[wintypes.HANDLE]
        handle=kernel.OpenProcess(0x1000,False,pid)
        if not handle:return False
        try:
            created,exited,kernel_time,user_time=(wintypes.FILETIME() for _ in range(4))
            if not kernel.GetProcessTimes(handle,ctypes.byref(created),ctypes.byref(exited),ctypes.byref(kernel_time),ctypes.byref(user_time)):return False
            start=((created.dwHighDateTime<<32)|created.dwLowDateTime)/10000000-11644473600
            return start>datetime.fromisoformat(ended_at.replace('Z','+00:00')).timestamp()
        finally:kernel.CloseHandle(handle)
    except (OSError,ValueError,TypeError):return False

def _windows_pid_alive(pid: int) -> bool | None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        error = ctypes.get_last_error()
        if error in {87, 1168}:
            return False
        # Access denied does not prove liveness. A complete system PID enumeration supplies
        # independent absence proof without requesting additional privileges.
        if error == 5 and _windows_pid_listed(pid) is False:
            return False
        return None
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return None
        return exit_code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _windows_pid_listed(pid: int) -> bool | None:
    """Bounded, unfiltered system enumeration; failure/truncation stays unknown."""
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.K32EnumProcesses.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD,
                                          ctypes.POINTER(wintypes.DWORD)]
        kernel.K32EnumProcesses.restype = wintypes.BOOL
        # Windows has no required-size return for this API. Equality means
        # possible truncation, never evidence that an unlisted PID is absent.
        pids = (wintypes.DWORD * 65536)()
        used = wintypes.DWORD()
        if not kernel.K32EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(used)):
            return None
        if not 0 < used.value < ctypes.sizeof(pids) or used.value % ctypes.sizeof(wintypes.DWORD):
            return None
        return pid in pids[:used.value // ctypes.sizeof(wintypes.DWORD)]
    except (OSError, AttributeError, ValueError, TypeError):
        return None


def _safe_json_fields(path: Path, fields: set[str], max_bytes: int = 4 * 1024 * 1024) -> dict[str, Any] | None:
    """Read selected scalar fields from a JSON object while skipping other values."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_size > max_bytes:
            return None
        with path.open("r", encoding="utf-8", newline="") as stream:
            def get() -> str:
                return stream.read(1)
            def peek() -> str:
                pos = stream.tell()
                value = stream.read(1)
                stream.seek(pos)
                return value
            def ws() -> None:
                while peek() and peek().isspace(): get()
            def string(capture: bool) -> str | None:
                if get() != '"': raise ValueError("json_invalid")
                raw = ['"'] if capture else None
                escaped = False
                while True:
                    ch = get()
                    if not ch: raise ValueError("json_invalid")
                    if capture:
                        raw.append(ch)
                        if len(raw) > 512: raise ValueError("json_scalar_too_large")
                    if escaped:
                        escaped = False
                    elif ch == "\\":
                        escaped = True
                    elif ch == '"':
                        return json.loads("".join(raw)) if capture and raw is not None else None
            # Skip nested values without decoding their text into application memory.
            def skip_any() -> None:
                ws(); ch = peek()
                if ch == '"': string(False); return
                if ch in "[{":
                    opening = get(); end = "]" if opening == "[" else "}"
                    ws()
                    if peek() == end: get(); return
                    while True:
                        if opening == "{":
                            string(False); ws()
                            if get() != ":": raise ValueError("json_invalid")
                        skip_any(); ws(); sep = get()
                        if sep == end: return
                        if sep != ",": raise ValueError("json_invalid")
                        ws()
                else:
                    while peek() and peek() not in ",}] \t\r\n": get()
            def scalar() -> Any:
                ws()
                if peek() == '"': return string(True)
                raw = []
                while peek() and peek() not in ",}] \t\r\n":
                    raw.append(get())
                    if len(raw) > 128: raise ValueError("json_scalar_too_large")
                return json.loads("".join(raw))
            ws()
            if get() != "{": return None
            result: dict[str, Any] = {}
            ws()
            if peek() == "}": get(); return result
            while True:
                key = string(True); ws()
                if get() != ":": return None
                ws()
                if key in fields:
                    result[key] = scalar()
                else:
                    skip_any()
                ws(); sep = get()
                if sep == "}": return result
                if sep != ",": return None
                ws()
    except Exception:
        return None


def _safe_route(value: str | None) -> str:
    if value is None or value == "":
        return "owner"
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
        raise ValueError("route_invalid")
    return value


class AgentRuntime:
    def __init__(self, project_root: str | Path, profile_root: str | Path,
                 surface: str = "owner", bound_route: str | None = None, *, source_session: str | None = None,
                 read_only: bool = False):
        self.project_root = Path(project_root).resolve(strict=True)
        self.profile_root = Path(profile_root).resolve(strict=True)
        if self.project_root != PROJECT_ROOT.resolve(strict=True):
            raise ValueError("project_root_mismatch")
        if surface not in {"owner", "group"}:
            raise ValueError("surface_invalid")
        self.surface = surface
        self.source_session = source_session
        self.read_only = bool(read_only)
        self.bound_route = _safe_route(bound_route)
        self.runtime_root = self.profile_root
        self._deferred_path: Path | None = None
        self._group_identity: dict[str, str] | None = None
        self._private_identity: dict[str, str] | None = None
        if surface == "owner" and self.bound_route != "owner":
            raise ValueError("owner_route_invalid")
        self.fixture = (self.profile_root / FIXTURE_MARKER).is_file()
        self.db_path = self._ledger_path()
        if surface == "owner":
            try:
                qq = _safe_json_fields(self.profile_root / "qq-private.json", {"thread_id", "master_qq", "bot_qq", "enabled"})
                model_config = model._read_config(self.profile_root)
                if (qq and qq.get("enabled") is True and qq.get("thread_id") == (source_session or model_config.get("thread_id"))
                        and model_config.get("thread_id") == (source_session or OWNER_SESSION)
                        and isinstance(qq.get("master_qq"), str) and re.fullmatch(r"[1-9][0-9]*", qq["master_qq"])
                        and isinstance(qq.get("bot_qq"), str) and re.fullmatch(r"[1-9][0-9]*", qq["bot_qq"])):
                    self._private_identity = {"session_id": qq["thread_id"], "peer_id": qq["master_qq"], "bot_id": qq["bot_qq"]}
            except Exception:
                self._private_identity = None
        self._lock = threading.RLock()
        self._processes: dict[str, subprocess.Popen[bytes]] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._cancelled: set[str] = set()
        self.selected_shared_thread_id: str | None = None
        self._pending_shared_rotation: dict[str, tuple[str, int]] = {}
        self._closed = False
        if not self.read_only:
            self._init_schema()

    def _ledger_path(self) -> Path:
        if self.fixture and self.surface == "owner" and self.source_session is None:
            path = self.profile_root / "runtime-data" / "companion.sqlite3"
        elif self.surface == "owner":
            path = self.profile_root / "qq-worker-state" / "accepted-ledger.sqlite"
        else:
            manifest_path = self.profile_root / "companion-routes.json"
            if manifest_path.is_symlink() or not manifest_path.is_file():
                raise RuntimeError("route_unready")
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest.get("schema") != "companion-routes-v1" or type(manifest.get("groups")) is not list:
                raise RuntimeError("route_unready")
            matches = [entry for entry in manifest["groups"] if type(entry) is dict and entry.get("key") == self.bound_route]
            if len(matches) != 1:
                raise RuntimeError("route_mismatch")
            entry = matches[0]
            if not isinstance(entry.get("runtime_root"), str) or not isinstance(entry.get("session_id"), str):
                raise RuntimeError("route_unready")
            raw_root = Path(entry["runtime_root"])
            route_root = raw_root.resolve(strict=True)
            routes_root = (self.profile_root / "group-routes").resolve(strict=True)
            if raw_root != route_root or not route_root.is_dir() or route_root.parent != routes_root:
                raise RuntimeError("route_mismatch")
            self.runtime_root = route_root
            if entry.get("enabled") is not True or entry.get("paused") is not False:
                raise RuntimeError("route_inactive")
            worker = json.loads((route_root / "worker-group.json").read_text(encoding="utf-8"))
            qq = json.loads((route_root / "qq-group.json").read_text(encoding="utf-8"))
            group_model = json.loads((route_root / "model-group.json").read_text(encoding="utf-8"))
            session = entry["session_id"]
            group_id, bot_id = str(worker.get("group_id", "")), str(qq.get("bot_qq", ""))
            if (not re.fullmatch(r"[1-9][0-9]*", group_id) or not re.fullmatch(r"[1-9][0-9]*", bot_id)
                    or worker.get("session_id") != session or qq.get("session_id") != session
                    or group_model.get("session_id") != session or qq.get("group_id") != group_id
                    or qq.get("account_id") != bot_id or group_model.get("group_id") != group_id
                    or group_model.get("bot_id") != bot_id or group_model.get("persona_path") != str(
                        self.project_root / "outputs" / "2026-10-27-gpt-companion-roadmap" / "runtime-data" / "persona" / "wakaba_mutsumi.md")
                    or worker.get("enabled") is not True or worker.get("paused") is not False
                    or qq.get("enabled") is not True or qq.get("paused") is not False
                    or group_model.get("enabled") is not True or group_model.get("paused") is not False):
                raise RuntimeError("route_mismatch")
            snapshot = {"sessionId": session, "groupId": group_id, "botId": bot_id, "accountId": bot_id}
            identity_value = hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
            self._group_identity = {"identity": identity_value, "session_id": session, "group_id": group_id, "bot_qq": bot_id}
            identity_file = route_root / "qq-group-worker-state" / "identity.json"
            if identity_file.is_symlink() or not identity_file.is_file():
                raise RuntimeError("route_unready")
            identity = json.loads(identity_file.read_text(encoding="utf-8"))
            if identity.get("identity") != identity_value:
                raise RuntimeError("route_mismatch")
            if not all(isinstance(identity.get(key), str) and identity[key] for key in ("session_id", "group_id", "bot_qq")):
                raise RuntimeError("route_unready")
            control = identity_file.parent / f"control-{identity_value}.json"
            if control.is_symlink() or not control.is_file():
                raise RuntimeError("route_unready")
            control_data = json.loads(control.read_text(encoding="utf-8"))
            if control_data.get("paused") is not False or control_data.get("stopped") is not False:
                raise RuntimeError("route_inactive")
            path = identity_file.parent / f"terminal-{identity_value}.sqlite"
            if not path.is_file() or path.is_symlink():
                raise RuntimeError("route_unready")
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
                marker = db.execute("SELECT value FROM terminal_meta WHERE key='identity'").fetchone()
                if not marker or marker[0] != identity_value or not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='terminal_events'").fetchone():
                    raise RuntimeError("route_unready")
            deferred = identity_file.parent / f"deferred-{identity_value}.sqlite"
            if deferred.exists():
                if deferred.is_symlink() or not deferred.is_file():
                    raise RuntimeError("route_unready")
                with closing(sqlite3.connect(f"file:{deferred}?mode=ro", uri=True)) as db:
                    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deferred_tasks'").fetchone():
                        raise RuntimeError("route_unready")
                self._deferred_path = deferred
        if not self.fixture:
            if (self.profile_root != self.project_root / "outputs" / "2026-10-27-gpt-companion-roadmap" / "runtime-data"
                    and not (self.source_session and self.profile_root.is_relative_to(DEFAULT_PROFILE_ROOT))):
                raise RuntimeError("profile_root_mismatch")
            if not path.is_file() or path.is_symlink():
                raise RuntimeError("ledger_unready")
        else:
            if not self.profile_root.is_dir() or not (self.profile_root / FIXTURE_MARKER).is_file():
                raise RuntimeError("fixture_marker_required")
            path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _connect(self) -> sqlite3.Connection:
        target = self.db_path.as_uri() + "?mode=ro" if self.read_only else str(self.db_path)
        conn = sqlite3.connect(target, uri=self.read_only, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as db:
            if self.surface == "owner" and not self.fixture:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='accepted_events'").fetchone():
                    raise RuntimeError("ledger_unready")
            db.execute("CREATE TABLE IF NOT EXISTS visible_agent_runs (run_id TEXT PRIMARY KEY, source TEXT NOT NULL, route TEXT NOT NULL, task_ref TEXT, request_id TEXT NOT NULL, prompt_hash TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, worker_pid INTEGER, cli_pid INTEGER, thread_id TEXT, result_text TEXT, error_code TEXT, delivery_status TEXT NOT NULL, scope_version TEXT NOT NULL, native_visible INTEGER NOT NULL DEFAULT 0, native_requested INTEGER NOT NULL DEFAULT 0, UNIQUE(route,request_id))")
            run_columns = {row["name"] for row in db.execute("PRAGMA table_info(visible_agent_runs)").fetchall()}
            for name, declaration in (("native_visible", "INTEGER NOT NULL DEFAULT 0"),
                                      ("native_requested", "INTEGER NOT NULL DEFAULT 0")):
                if name not in run_columns:
                    db.execute(f"ALTER TABLE visible_agent_runs ADD COLUMN {name} {declaration}")
            db.execute("CREATE TABLE IF NOT EXISTS visible_agent_events (run_id TEXT NOT NULL, seq INTEGER NOT NULL, event_type TEXT NOT NULL, at TEXT NOT NULL, metadata_json TEXT NOT NULL, PRIMARY KEY(run_id,seq))")
            db.execute("CREATE TABLE IF NOT EXISTS visible_agent_delivery (route TEXT NOT NULL, task_ref TEXT NOT NULL, source TEXT NOT NULL, stage TEXT NOT NULL, run_id TEXT, updated_at TEXT NOT NULL, PRIMARY KEY(route,task_ref))")
            db.execute("CREATE TABLE IF NOT EXISTS visible_agent_actions (route TEXT NOT NULL, task_ref TEXT NOT NULL, source TEXT NOT NULL, run_id TEXT NOT NULL, action_id TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL, receipt_id TEXT, turn_closed INTEGER NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(route,action_id))")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS visible_agent_one_active_per_route ON visible_agent_runs(route) WHERE source='plugin' AND status IN ('queued','running')")

    def _scope(self, route: str | None) -> str:
        requested = self.bound_route if route is None else _safe_route(route)
        if requested != self.bound_route:
            raise ValueError("scope_mismatch")
        if self.surface == "group" and not self.fixture:
            self._ensure_group_active()
        return requested

    def _ensure_group_active(self) -> None:
        if not self._group_identity:
            raise ValueError("route_unready")
        manifest = self.profile_root / "companion-routes.json"
        if manifest.is_symlink() or not manifest.is_file():
            raise ValueError("route_unready")
        data = json.loads(manifest.read_text(encoding="utf-8"))
        entries = [entry for entry in data.get("groups", []) if type(entry) is dict and entry.get("key") == self.bound_route]
        if data.get("schema") != "companion-routes-v1" or len(entries) != 1:
            raise ValueError("route_unready")
        entry = entries[0]
        if (entry.get("runtime_root") != str(self.runtime_root) or entry.get("session_id") != self._group_identity["session_id"]
                or entry.get("enabled") is not True or entry.get("paused") is not False):
            raise ValueError("route_inactive")
        configs: dict[str, dict[str, Any]] = {}
        for name in ("worker-group.json", "qq-group.json", "model-group.json"):
            path = self.runtime_root / name
            if path.is_symlink() or not path.is_file():
                raise ValueError("route_unready")
            config = json.loads(path.read_text(encoding="utf-8"))
            configs[name] = config
            if config.get("enabled") is not True or config.get("paused") is not False:
                raise ValueError("route_inactive")
        worker, qq, model_config = configs["worker-group.json"], configs["qq-group.json"], configs["model-group.json"]
        group_id, bot_id, session = str(worker.get("group_id", "")), str(qq.get("bot_qq", "")), entry["session_id"]
        if (worker.get("session_id") != session or qq.get("session_id") != session
                or model_config.get("session_id") != session or qq.get("group_id") != group_id
                or qq.get("account_id") != bot_id or model_config.get("group_id") != group_id
                or model_config.get("bot_id") != bot_id):
            raise ValueError("route_mismatch")
        snapshot = {"sessionId": session, "groupId": group_id, "botId": bot_id, "accountId": bot_id}
        current_identity = hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
        if current_identity != self._group_identity["identity"]:
            raise ValueError("route_mismatch")
        control = self.runtime_root / "qq-group-worker-state" / f"control-{self._group_identity['identity']}.json"
        if control.is_symlink() or not control.is_file():
            raise ValueError("route_unready")
        control_data = json.loads(control.read_text(encoding="utf-8"))
        if control_data.get("paused") is not False or control_data.get("stopped") is not False:
            raise ValueError("route_inactive")

    def _row(self, run_id: str, route: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            if self.read_only and not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='visible_agent_runs'").fetchone():
                return None
            row = db.execute("SELECT * FROM visible_agent_runs WHERE run_id=? AND route=?", (run_id, route)).fetchone()
            if row is None:
                return None
            events = db.execute("SELECT event_type,at,metadata_json FROM visible_agent_events WHERE run_id=? ORDER BY seq", (run_id,)).fetchall() if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='visible_agent_events'").fetchone() else []
            actions = db.execute("SELECT action_id,kind,status,receipt_id,turn_closed,updated_at FROM visible_agent_actions WHERE route=? AND task_ref=? AND run_id=? ORDER BY updated_at,action_id",
                                 (route, row["task_ref"], run_id)).fetchall() if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='visible_agent_actions'").fetchone() else []
            action_map={a["action_id"]:{"action_id":a["action_id"],"kind":a["kind"],"status":a["status"],
                **({"receipt_id":a["receipt_id"]} if a["receipt_id"] is not None else {}),
                "turn_closed":bool(a["turn_closed"]),"updated_at":a["updated_at"]} for a in actions}
            try:
                source_actions=self._source_actions(db,row["task_ref"],run_id,None) if row["task_ref"] else None
            except (sqlite3.Error,ValueError,TypeError):
                source_actions=None
            if source_actions:
                for action in source_actions[1]:
                    prior=action_map.get(action["action_id"])
                    status="unknown" if prior and prior["status"]=="unknown" or action["status"]=="unknown" else action["status"]
                    action_map[action["action_id"]]={"action_id":action["action_id"],"kind":action["kind"],"status":status,
                        **({"receipt_id":action["receipt_id"]} if action.get("receipt_id") is not None else {}),
                        "turn_closed":source_actions[0],"updated_at":row["updated_at"]}
        return {"run_id": row["run_id"], "source": row["source"], "route": row["route"],
                "task_ref": row["task_ref"], "status": row["status"], "created_at": row["created_at"],
                "updated_at": row["updated_at"], "worker_pid": row["worker_pid"], "cli_pid": row["cli_pid"],
                "thread_id": row["thread_id"], "result_text": row["result_text"], "error_code": row["error_code"],
                "native_visible": bool(row["native_visible"]),
                "delivery_status": row["delivery_status"], "events": [dict(type=e["event_type"], timestamp=e["at"], **json.loads(e["metadata_json"])) for e in events],
                "actions": list(action_map.values()),
                "turn_closed": any(bool(a["turn_closed"]) for a in action_map.values())}

    def _drawing_rows(self, limit: int) -> list[dict[str, Any]]:
        if self.surface == "group":
            identity = self._group_identity
            path = self._deferred_path
            if not identity or path is None:
                return []
        else:
            identity = self._private_identity
            path = self.runtime_root / "qq-worker-state" / "deferred-tasks.sqlite"
            if not identity:
                return []
        if not path.exists():
            return []
        if path.is_symlink() or not path.is_file():
            return []
        try:
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)) as db:
                db.row_factory = sqlite3.Row
                columns = {row[1] for row in db.execute("PRAGMA table_info(deferred_tasks)").fetchall()}
                common = {"task_id", "session_id", "status", "run_id", "result_id", "result_hash", "created_at", "updated_at", "unknown_reason", "receipt_state"}
                if not common.issubset(columns):
                    return []
                fields = "task_id,status,run_id,result_id,result_hash,created_at,updated_at,unknown_reason,receipt_state"
                fields += ",consumption_state" if "consumption_state" in columns else ",NULL AS consumption_state"
                if self.surface == "group":
                    if not {"group_id", "bot_id"}.issubset(columns): return []
                    rows = db.execute(f"SELECT {fields} FROM deferred_tasks WHERE session_id=? AND group_id=? AND bot_id=? ORDER BY created_at DESC LIMIT ?",
                                      (identity["session_id"], identity["group_id"], identity["bot_qq"], limit)).fetchall()
                else:
                    if not {"bot_id", "conversation_kind", "conversation_id"}.issubset(columns): return []
                    rows = db.execute(f"SELECT {fields} FROM deferred_tasks WHERE session_id=? AND bot_id=? AND conversation_kind='private' AND conversation_id=? ORDER BY created_at DESC LIMIT ?",
                                      (identity["session_id"], identity["bot_id"], identity["peer_id"], limit)).fetchall()
        except Exception:
            return []
        projected = []
        for row in rows:
            projected.append({"run_id": "deferred:" + row["task_id"], "source": "qq_drawing",
                "route": self.bound_route, "task_ref": row["task_id"], "status": row["status"],
                "created_at": row["created_at"], "updated_at": row["updated_at"], "worker_pid": None,
                "cli_pid": None, "thread_id": None, "native_visible": False, "result_text": None,
                "error_code": row["unknown_reason"] if row["status"] == "unknown" else None,
                "deferred_status": row["status"],
                "delivery_status": row["receipt_state"],
                "receipt_state": row["receipt_state"], "consumption_state": row["consumption_state"],
                "artifacts": ([{"artifact_id": row["result_id"], "sha256": row["result_hash"]}]
                              if row["result_id"] and row["result_hash"] else []),
                "agent_run_id": row["run_id"],
                "events": [{"type": "deferred.snapshot." + row["status"], "timestamp": row["updated_at"], "source": "current_ledger_snapshot"}]})
        return projected

    def start_run(self, prompt: str, request_id: str, route: str | None = None) -> dict[str, Any]:
        scope = self._scope(route)
        if self.read_only:
            return {"status":"refused","error_code":"runtime_read_only"}
        if self._closed:
            return {"status": "refused", "error_code": "runtime_closed"}
        if not isinstance(prompt, str) or not prompt.strip() or "\x00" in prompt or len(prompt) > MAX_PROMPT_CHARS:
            return {"status": "refused", "error_code": "prompt_invalid"}
        if (not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,120}", request_id)
                or request_id.startswith("source:")):
            return {"status": "refused", "error_code": "request_id_invalid"}
        digest = _hash(prompt)
        with self._lock, closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT * FROM visible_agent_runs WHERE route=? AND request_id=?", (scope, request_id)).fetchone()
            if prior:
                if prior["prompt_hash"] != digest:
                    return {"status": "refused", "error_code": "idempotency_conflict"}
                return self._row(prior["run_id"], scope) or {"status": "unknown", "error_code": "ledger_read_failed"}
            active = db.execute("SELECT 1 FROM visible_agent_runs WHERE route=? AND source='plugin' AND status IN ('queued','running')", (scope,)).fetchone()
            if active:
                return {"status": "refused", "error_code": "active_run_exists"}
            run_id = str(uuid.uuid4())
            now = _now()
            db.execute("INSERT INTO visible_agent_runs (run_id,source,route,task_ref,request_id,prompt_hash,status,created_at,updated_at,worker_pid,cli_pid,thread_id,result_text,error_code,delivery_status,scope_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (run_id, "plugin", scope, None, request_id, digest, "queued", now, now,
                        os.getpid(), None, None, None, None, "not_sent", "gptniang-visible-v1"))
            db.commit()
        thread = threading.Thread(target=self._run_thread, args=(run_id, scope, prompt), daemon=True, name="visible-agent-"+run_id[:8])
        self._threads[run_id] = thread
        try:
            thread.start()
        except Exception:
            self._threads.pop(run_id, None)
            with closing(self._connect()) as db:
                db.execute("UPDATE visible_agent_runs SET status='unknown',updated_at=?,error_code='worker_start_failed' WHERE run_id=?", (_now(), run_id))
        return self._row(run_id, scope) or {"status": "unknown", "error_code": "ledger_read_failed"}

    def _run_thread(self, run_id: str, route: str, prompt: str) -> None:
        try:
            self._execute(run_id, route, prompt)
        finally:
            with self._lock:
                self._threads.pop(run_id, None)

    def _event(self, run_id: str, route: str, value: dict[str, Any]) -> None:
        kind = value.get("type")
        if kind not in SAFE_EVENT_TYPES:
            return
        metadata = {k: v for k, v in value.items() if k in {"thread_id", "turn_id", "item_type"}
                    and isinstance(v, str) and len(v) <= 160}
        if kind == "execution.transport_trace":
            metadata = {key: value[key] for key, allowed in TRANSPORT_TRACE_FIELDS.items()
                        if isinstance(value.get(key), str) and value[key] in allowed}
            elapsed = value.get("duration_ms")
            if type(elapsed) is int and 0 <= elapsed <= 600_000:
                metadata["duration_ms"] = elapsed
        elif kind == "execution.failure":
            for key, allowed in {
                "category": model.SAFE_FAILURE_CATEGORIES | {"execution_unknown"},
                "phase": {"character_execution", "initialize", "config/read", "thread/start", "thread/resume", "turn/start"},
                "exception_type": {"SafeFailure", "ValueError", "TypeError", "KeyError", "AttributeError", "NameError", "OSError", "RuntimeError", "Exception"},
            }.items():
                if isinstance(value.get(key), str) and value[key] in allowed:
                    metadata[key] = value[key]
        with closing(self._connect()) as db:
            rotation = self._pending_shared_rotation.get(run_id) if kind == "thread.started" else None
            if rotation:
                row = db.execute("SELECT source,route,native_requested FROM visible_agent_runs WHERE run_id=?", (run_id,)).fetchone()
                selection_row = db.execute("SELECT metadata_json FROM visible_agent_events WHERE run_id=? AND event_type='thread.selected' ORDER BY seq DESC LIMIT 1",
                                           (run_id,)).fetchone()
                try:
                    selection = json.loads(selection_row[0]) if selection_row else None
                except (TypeError, ValueError):
                    raise model.SafeFailure("native_resume_unavailable")
                expected_source = "qq_private" if self.surface == "owner" else "qq_group"
                if (not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", run_id)
                        or not row or row["source"] != expected_source or row["route"] != route or not row["native_requested"]
                        or not isinstance(selection, dict) or selection.get("mode") != "rotate"
                        or selection.get("previous_thread_id") != rotation[0] or selection.get("generation") != rotation[1]
                        or not isinstance(metadata.get("thread_id"), str) or metadata["thread_id"] == rotation[0]):
                    raise model.SafeFailure("foreign_session")
                metadata["rotation_from_thread_id"] = rotation[0]
                metadata["thread_generation"] = rotation[1]
            seq = int(db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM visible_agent_events WHERE run_id=?", (run_id,)).fetchone()[0])
            db.execute("INSERT INTO visible_agent_events VALUES(?,?,?,?,?)", (run_id, seq, kind, _now(), json.dumps(metadata, separators=(",", ":"))))
            if kind == "execution.transport_trace":
                return
            native = db.execute("SELECT native_requested FROM visible_agent_runs WHERE run_id=? AND route=?",
                                (run_id, route)).fetchone()
            thread_id = metadata.get("thread_id")
            native_visible = bool(native and native["native_requested"] and kind == "thread.started"
                                  and isinstance(thread_id, str) and NATIVE_THREAD_ID_RE.fullmatch(thread_id))
            db.execute("UPDATE visible_agent_runs SET thread_id=COALESCE(?,thread_id),native_visible=CASE WHEN ? THEN 1 ELSE native_visible END,updated_at=? WHERE run_id=? AND route=?",
                       (thread_id, native_visible, _now(), run_id, route))

    @staticmethod
    def _select_clean_shared_history(history, *, allow_prethread_unknown=False) -> str | None:
        if len(history) > 10000:
            raise model.SafeFailure("native_resume_unavailable")
        if allow_prethread_unknown:
            unresolved = [r for r in history if r["thread_id"] is None]
            if unresolved:
                # A new input may reuse an existing clean thread, never retry
                # or mutate this unbound predecessor. No fresh thread is made.
                if len(unresolved) != 1:
                    raise model.SafeFailure("native_resume_unavailable")
                row = unresolved[0]
                if ((row["status"], row["delivery_status"], row["error_code"]) !=
                        ("unknown", "not_sent", "execution_unknown")
                        or type(row["cli_pid"]) is not int or row["cli_pid"] <= 0
                        or _pid_alive(row["cli_pid"]) is not False):
                    raise model.SafeFailure("native_resume_unavailable")
                history = [r for r in history if r["thread_id"] is not None]
                if not history:
                    raise model.SafeFailure("native_resume_unavailable")
        if not history:
            return None
        ids = {r["thread_id"] for r in history}
        if (len(ids) != 1 or any(not r["thread_id"] or not NATIVE_THREAD_ID_RE.fullmatch(r["thread_id"])
                or ((r["status"], r["delivery_status"]) not in
                {("completed", "send_accepted"), ("silent", "silent")} and not dict(r).get("inactive_history")) for r in history)):
            raise model.SafeFailure("native_resume_unavailable")
        return next(iter(ids))

    def _shared_history_pages(self, db, history):
        """Validate explicit, route-scoped execution-thread rotations and return each page."""
        pages: dict[str, list[dict[str, Any]]] = {}
        for row in history:
            if not row["thread_id"]:
                continue
            if (row["source"] not in {"qq_private", "qq_group"} or row["route"] != self.bound_route
                    or not row["native_requested"] or not NATIVE_THREAD_ID_RE.fullmatch(row["thread_id"])):
                raise model.SafeFailure("native_resume_unavailable")
            pages.setdefault(row["thread_id"], []).append(dict(row))
        if len(pages) <= 1:
            thread_id = next(iter(pages), None)
            return thread_id, pages, 0

        rows_by_id = {row["run_id"]: row for row in history}
        rotations: dict[str, tuple[str, int, str]] = {}
        for run_id in rows_by_id:
            events = db.execute("SELECT event_type,metadata_json,at FROM visible_agent_events WHERE run_id=? AND event_type='thread.started' ORDER BY seq",
                                (run_id,)).fetchall()
            started_ids = set()
            explicit_rotation = None
            for event in events:
                try:
                    metadata = json.loads(event["metadata_json"])
                except (TypeError, ValueError):
                    raise model.SafeFailure("native_resume_unavailable")
                if not isinstance(metadata, dict):
                    raise model.SafeFailure("native_resume_unavailable")
                child = metadata.get("thread_id")
                if isinstance(child, str):
                    started_ids.add(child)
                parent = metadata.get("rotation_from_thread_id")
                generation = metadata.get("thread_generation")
                if parent is None and generation is None:
                    continue
                row = rows_by_id[run_id]
                if (not isinstance(child, str) or row["thread_id"] != child or child == parent
                        or not isinstance(parent, str) or type(generation) is not int or generation < 1
                        or explicit_rotation is not None):
                    raise model.SafeFailure("native_resume_unavailable")
                explicit_rotation = (parent, generation)
            row = rows_by_id[run_id]
            if len(started_ids) > 1:
                raise model.SafeFailure("native_resume_unavailable")
            if row["thread_id"] and row["thread_id"] not in started_ids:
                raise model.SafeFailure("native_resume_unavailable")
            selection = self._thread_selection(run_id, db=db)
            selected_rotation = None
            if selection:
                if selection["mode"] == "reuse":
                    if row["thread_id"] and selection["selected_thread_id"] != row["thread_id"]:
                        raise model.SafeFailure("native_resume_unavailable")
                    if explicit_rotation is not None:
                        raise model.SafeFailure("native_resume_unavailable")
                elif selection["mode"] == "initial":
                    if explicit_rotation is not None:
                        raise model.SafeFailure("native_resume_unavailable")
                elif selection["mode"] == "rotate":
                    if row["thread_id"] is not None and (not started_ids or row["thread_id"] not in started_ids):
                        raise model.SafeFailure("native_resume_unavailable")
                    if started_ids and row["thread_id"] not in started_ids:
                        raise model.SafeFailure("native_resume_unavailable")
                    selected_rotation = (selection["previous_thread_id"], selection["generation"])
                    if explicit_rotation is not None and explicit_rotation != selected_rotation:
                        raise model.SafeFailure("native_resume_unavailable")
            elif explicit_rotation is not None:
                selected_rotation = explicit_rotation
            if row["thread_id"] and selected_rotation is not None:
                if row["thread_id"] in rotations:
                    raise model.SafeFailure("native_resume_unavailable")
                rotations[row["thread_id"]] = (*selected_rotation, row["created_at"])

        if not rotations or not set(rotations).issubset(pages):
            raise model.SafeFailure("native_resume_unavailable")
        roots = set(pages) - set(rotations)
        if len(roots) != 1:
            raise model.SafeFailure("native_resume_unavailable")
        root = next(iter(roots))
        generation_by_page = {root: 0}
        remaining = dict(rotations)
        while remaining:
            progressed = False
            for child, (parent, generation, child_created) in list(remaining.items()):
                if parent not in generation_by_page:
                    continue
                parent_rows = pages.get(parent, [])
                parent_latest = max((row["created_at"] for row in parent_rows), default="")
                if (generation != generation_by_page[parent] + 1 or child_created <= parent_latest
                        or any(row["created_at"] >= child_created for row in parent_rows)):
                    raise model.SafeFailure("native_resume_unavailable")
                generation_by_page[child] = generation
                del remaining[child]
                progressed = True
            if not progressed:
                raise model.SafeFailure("native_resume_unavailable")
        heads = set(pages) - {parent for parent, _gen, _created in rotations.values()}
        if len(heads) != 1 or len(generation_by_page) != len(pages):
            raise model.SafeFailure("native_resume_unavailable")
        head = next(iter(heads))
        return head, pages, generation_by_page[head]

    def _deferred_execution_inflight(self, current_task_ref: str | None = None) -> bool:
        if self.surface == "group":
            path = self._deferred_path
        else:
            path = self.runtime_root / "qq-worker-state" / "deferred-tasks.sqlite"
        if path is None or not path.exists():
            return False
        if path.is_symlink() or not path.is_file():
            return True
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='deferred_tasks'").fetchone():
                    return True
                columns = {row[1] for row in db.execute("PRAGMA table_info(deferred_tasks)").fetchall()}
                if not {"session_id", "status", "task_id"}.issubset(columns):
                    return True
                clauses = ["session_id=?", "status IN ('pending','claimed','ready','delivering')"]
                values: list[Any] = [(self._group_identity or {}).get("session_id") if self.surface == "group" else (self.source_session or OWNER_SESSION)]
                if "consumption_state" in columns:
                    clauses.append("(consumption_state IS NULL OR consumption_state NOT IN ('consumed','attention'))")
                if self.surface == "group":
                    if not {"group_id", "bot_id"}.issubset(columns):
                        return True
                    clauses.extend(["group_id=?", "bot_id=?"])
                    identity = self._group_identity or {}
                    values.extend([identity.get("group_id"), identity.get("bot_qq")])
                if isinstance(current_task_ref, str) and current_task_ref.startswith("task."):
                    clauses.append("task_id<>?")
                    values.append(current_task_ref[5:])
                return bool(db.execute("SELECT 1 FROM deferred_tasks WHERE " + " AND ".join(clauses) + " LIMIT 1", values).fetchone())
        except (OSError, sqlite3.Error, ValueError):
            return True

    def _shared_page_can_rotate(self, db, thread_id: str, page_rows, *, current_task_ref: str,
                                check_deferred: bool = True) -> bool:
        if not page_rows or check_deferred and self._deferred_execution_inflight(current_task_ref):
            return False
        if db.execute("SELECT 1 FROM visible_agent_runs WHERE route=? AND source=? AND native_requested=1 AND status IN ('queued','running') LIMIT 1",
                      (self.bound_route, page_rows[0]["source"])).fetchone():
            return False
        for row in page_rows:
            if type(row["cli_pid"]) is not int or row["cli_pid"] <= 0 or not _source_process_gone(row["cli_pid"], row["updated_at"]):
                return False
            if row["status"] in {"queued", "running"}:
                return False
            if row["status"] not in {"completed", "silent"} and not row.get("inactive_history"):
                return False
        last = max(page_rows, key=lambda row: row["created_at"])
        return _native_turn_finished(thread_id) or self._native_thread_inactive(last)

    def _native_latest_timeout_compacted(self, db, thread_id: str) -> bool:
        """Recognize pressure only from the page's latest timed-out native run."""
        if not isinstance(thread_id, str) or not NATIVE_THREAD_ID_RE.fullmatch(thread_id):
            return False
        source = "qq_private" if self.surface == "owner" else "qq_group"
        row = db.execute(
            "SELECT run_id,status,error_code,thread_id,native_requested FROM visible_agent_runs "
            "WHERE route=? AND source=? AND thread_id=? AND native_requested=1 "
            "ORDER BY created_at DESC LIMIT 1",
            (self.bound_route, source, thread_id)).fetchone()
        if (not row or row["thread_id"] != thread_id or row["native_requested"] != 1
                or row["status"] != "interrupted" or row["error_code"] != "timeout"):
            return False
        events = db.execute(
            "SELECT event_type,metadata_json FROM visible_agent_events WHERE run_id=? "
            "AND event_type IN ('item.started','item.updated','item.completed')",
            (row["run_id"],)).fetchall()
        for event in events:
            try:
                metadata = json.loads(event["metadata_json"])
            except (TypeError, ValueError):
                return False
            if not isinstance(metadata, dict):
                return False
            if metadata.get("item_type") == "context_compaction":
                return True
        return False

    def _native_thread_archived(self, thread_id: str):
        # Marked fixtures must never read the operator's production Codex database.
        return None if self.fixture else _native_thread_archived(thread_id)

    def _native_thread_inactive(self, row, cache=None):
        """Current authenticated host proof, never a fabricated completed turn.

        The binding and host descriptor must predate this run; a replacement
        host cannot prove that a turn on a different host has stopped.
        """
        if self.fixture or not NATIVE_THREAD_ID_RE.fullmatch(row["thread_id"] or ""):
            return False
        try:
            binding = DEFAULT_PROFILE_ROOT / "character-execution.json"
            created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")).timestamp()
            if binding.is_symlink() or binding.stat().st_size > 16384 or binding.stat().st_mtime > created:
                return False
            config = json.loads(binding.read_text(encoding="utf-8"))
            descriptor = Path(config["descriptor_path"])
            if (descriptor.is_symlink() or descriptor.resolve(strict=True) != descriptor.absolute()
                    or not descriptor.is_relative_to(DEFAULT_PROFILE_ROOT / "qq-worker-state")
                    or descriptor.stat().st_mtime > created):
                return False
            key = (str(descriptor), descriptor.stat().st_mtime_ns, binding.stat().st_mtime_ns, row["thread_id"])
            if cache is not None and key in cache:
                return cache[key]
            result = subprocess.run([config["node_path"], str(PACKAGE_DIR / "desktop-transport" / "source_thread_state.mjs"),
                str(descriptor), row["thread_id"]], capture_output=True, timeout=12,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if result.returncode != 0 or len(result.stdout) > 4096:
                return False
            proof = json.loads(result.stdout)
            inactive = (proof.get("thread_id") == row["thread_id"] and proof.get("read_only") is True
                    and proof.get("status") in {"idle", "notLoaded"})
            if cache is not None:
                cache[key] = inactive
            return inactive
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            return False

    def _terminal_delivery_history(self, db, history):
        """Project a proven delivered turn, without rewriting its timeout history."""
        if len(history) > 10000:
            raise model.SafeFailure("native_resume_unavailable")
        result, finished, inactive = [], {}, {}
        if len({row["thread_id"] for row in history if row["thread_id"]}) > 1:
            self._shared_history_pages(db, history)
        expected_source = "qq_private" if self.surface == "owner" else "qq_group"
        known_threads = {row["thread_id"] for row in history if row["thread_id"]}
        for original in history:
            row = dict(original)
            # A known resume-busy refusal occurred before a new native turn.
            # It has no thread ownership to add to the historical selector;
            # keeping it here must not poison later, independent inputs.
            if (row["source"] == expected_source and row["route"] == self.bound_route
                    and row["native_requested"] == 1 and row["thread_id"] is None
                    and row["status"] == "failed" and row["error_code"] == "native_resume_unavailable"
                    and row["delivery_status"] in {"not_sent", "interrupted"}
                    and type(row["cli_pid"]) is int and _source_process_gone(row["cli_pid"], row["updated_at"])
                    and not db.execute("SELECT 1 FROM visible_agent_events WHERE run_id=? AND event_type NOT IN ('execution.failure','thread.selected','execution.transport_trace') LIMIT 1", (row["run_id"],)).fetchone()
                    and (not db.execute("SELECT 1 FROM visible_agent_events WHERE run_id=? AND event_type='thread.selected' LIMIT 1", (row["run_id"],)).fetchone()
                         or ((selection := self._thread_selection(row["run_id"])) is not None
                             and selection.get("mode") == "reuse"
                             and selection.get("selected_thread_id") in known_threads))
                    and not db.execute("SELECT 1 FROM visible_agent_delivery WHERE run_id=? AND stage IN ('send_accepted','send_unknown','silent') LIMIT 1", (row["run_id"],)).fetchone()):
                continue
            persisted_key = (row["thread_id"], None)
            def persisted_inactive():
                if persisted_key not in finished:
                    finished[persisted_key] = _native_turn_finished(row["thread_id"])
                return finished[persisted_key]
            # Historical outcome is not session ownership. A bound, inactive
            # predecessor may remain UNKNOWN without replaying its task.
            if (row["source"] == expected_source and row["route"] == self.bound_route
                    and row["native_requested"] == 1 and row["thread_id"]
                    and row["status"] in {"failed", "interrupted", "unknown", "completed", "silent"}
                    and (row["status"], row["delivery_status"]) not in
                        {("completed", "send_accepted"), ("silent", "silent")}
                    and type(row["cli_pid"]) is int and row["cli_pid"] > 0
                    and _source_process_gone(row["cli_pid"], row["updated_at"])
                    and (self._native_thread_inactive(row, inactive)
                         or (row["delivery_status"] != "send_accepted" and persisted_inactive()))):
                row["inactive_history"] = True
            if (row["source"] == expected_source and row["route"] == self.bound_route
                    and row["native_requested"] == 1 and row["status"] == "interrupted"
                    and row["error_code"] == "timeout" and row["delivery_status"] == "send_accepted"
                    and row["thread_id"] and type(row["cli_pid"]) is int and row["cli_pid"] > 0):
                committed = db.execute("SELECT 1 FROM visible_agent_delivery WHERE route=? AND source=? AND task_ref=? AND run_id=? AND stage='send_accepted'",
                    (self.bound_route, expected_source, row["task_ref"], row["run_id"])).fetchone()
                if committed and _pid_alive(row["cli_pid"]) is False:
                    thread = row["thread_id"]
                    event = db.execute("SELECT metadata_json FROM visible_agent_events WHERE run_id=? AND event_type='turn.started' ORDER BY seq DESC LIMIT 1", (row["run_id"],)).fetchone()
                    turn = json.loads(event[0]).get("turn_id") if event else None
                    if isinstance(turn, str) and NATIVE_THREAD_ID_RE.fullmatch(turn):
                        key = (thread, turn)
                        if key not in finished:
                            finished[key] = _native_turn_finished(thread, turn)
                        if finished[key]:
                            row["status"] = "completed"
            result.append(row)
        return result

    def source_execution_lifecycle(self, task_ref: str, default: str = "shared") -> str:
        """Read the exact source's persisted mode; this never authorizes recovery."""
        modes = {"gptniang-visible-v1": "shared", "gptniang-visible-v1:episode": "episode",
                 conversation_session.SESSION_SCOPE: "session24h"}
        if (not isinstance(task_ref, str) or not SOURCE_TASK_REF_RE.fullmatch(task_ref)
                or default not in {"shared", "episode", "session24h"}):
            raise model.SafeFailure("input_invalid")
        source = "qq_private" if self.surface == "owner" else "qq_group"
        with closing(self._connect()) as db:
            rows = db.execute("SELECT DISTINCT scope_version FROM visible_agent_runs WHERE route=? AND source=? AND task_ref=? LIMIT 2",
                              (self.bound_route, source, task_ref)).fetchall()
        if not rows:
            return default
        if len(rows) != 1 or rows[0]["scope_version"] not in modes:
            raise model.SafeFailure("source_recovery_unavailable")
        return modes[rows[0]["scope_version"]]

    def register_source_run(self, task_ref: str, *, native_visible: bool = False, shared_thread_id: str | None = None,
                            execution_lifecycle: str = "shared") -> str:
        if not SOURCE_TASK_REF_RE.fullmatch(task_ref or ""):
            raise model.SafeFailure("input_invalid")
        if type(native_visible) is not bool or execution_lifecycle not in {"shared", "episode", "session24h"}:
            raise model.SafeFailure("input_invalid")
        episode = execution_lifecycle == "episode"
        session24h = execution_lifecycle == "session24h"
        if (episode or session24h) and (not native_visible or shared_thread_id not in (None, "auto")):
            raise model.SafeFailure("foreign_session")
        if episode:
            self.selected_shared_thread_id = None
        if session24h:
            shared_thread_id = "auto"
        automatic_shared = shared_thread_id == "auto"
        if automatic_shared and not native_visible:
            raise model.SafeFailure("foreign_session")
        if shared_thread_id is not None and not automatic_shared and (not native_visible or not self.verify_shared_thread_origin(shared_thread_id)):
            raise model.SafeFailure("foreign_session")
        run_id, now = str(uuid.uuid4()), _now()
        source = "qq_private" if self.surface == "owner" else "qq_group"
        scope_version = ("gptniang-visible-v1:episode" if episode else
                         conversation_session.SESSION_SCOPE if session24h else "gptniang-visible-v1")
        rotation: tuple[str, int] | None = None
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT * FROM visible_agent_runs WHERE route=? AND source=? AND task_ref=?", (self.bound_route, source, task_ref)).fetchone()
            active = db.execute("SELECT run_id FROM visible_agent_runs WHERE route=? AND source=? AND native_requested=1 "
                                "AND status IN ('queued','running') LIMIT 1", (self.bound_route, source)).fetchone()
            if active and native_visible:
                # Shared and episode foreground turns share the same route lane.
                # Deferred work has its own ledger and is intentionally not queried here.
                raise model.SafeFailure("native_resume_unavailable")
            if prior:
                prior_selection = None
                prior_modes = {"gptniang-visible-v1": "shared", "gptniang-visible-v1:episode": "episode",
                               conversation_session.SESSION_SCOPE: "session24h"}
                prior_lifecycle = prior_modes.get(prior["scope_version"])
                if execution_lifecycle != prior_lifecycle:
                    raise model.SafeFailure("agent_task_already_registered")
                if (session24h and prior["thread_id"] and conversation_session.session_is_sealed(
                        db, prior["thread_id"], source, self.bound_route)):
                    raise model.SafeFailure("source_recovery_unavailable")
                if (episode and native_visible and prior["native_requested"] and task_ref.startswith("task.")
                        and self._can_resume_unsent_result(db, prior, task_ref)):
                    self.selected_shared_thread_id = prior["thread_id"]
                    db.execute("UPDATE visible_agent_runs SET status='queued',worker_pid=?,cli_pid=NULL,error_code=NULL,"
                               "result_text=NULL,delivery_status='not_sent',updated_at=? WHERE run_id=?",
                               (os.getpid(), now, prior["run_id"]))
                    seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM visible_agent_events WHERE run_id=?",
                                     (prior["run_id"],)).fetchone()[0]
                    db.execute("INSERT INTO visible_agent_events VALUES(?,?,?,?,?)",
                               (prior["run_id"], seq, "execution.result_resumed", now, "{}"))
                    db.commit()
                    return prior["run_id"]
                if episode:
                    if not prior["native_requested"] or not native_visible:
                        raise model.SafeFailure("native_resume_unavailable")
                    prior_selection = prior["thread_id"]
                elif automatic_shared:
                    if db.execute("SELECT 1 FROM visible_agent_runs WHERE route=? AND source=? AND native_requested=1 AND scope_version=? AND run_id<>? AND status IN ('queued','running') LIMIT 1",
                                  (self.bound_route, source, scope_version, prior["run_id"])).fetchone():
                        raise model.SafeFailure("native_resume_unavailable")
                    history = db.execute("SELECT run_id,source,route,task_ref,thread_id,status,delivery_status,error_code,cli_pid,native_requested,created_at,updated_at,worker_pid FROM visible_agent_runs "
                        "WHERE route=? AND source=? AND native_requested=1 AND scope_version=? LIMIT 10001",
                        (self.bound_route, source, scope_version)).fetchall()
                    projected = self._terminal_delivery_history(db, history)
                    head, pages, generation = self._shared_history_pages(db, projected)
                    selection = self._thread_selection(prior["run_id"])
                    if prior["thread_id"]:
                        prior_selection = prior["thread_id"]
                    elif selection and selection.get("mode") == "reuse":
                        prior_selection = selection.get("selected_thread_id")
                        if prior_selection not in pages:
                            raise model.SafeFailure("source_recovery_unavailable")
                    elif selection and selection.get("mode") == "rotate":
                        # A pre-thread start may have succeeded remotely without
                        # persisting its ID; never retry that old task on a new page.
                        raise model.SafeFailure("source_recovery_unavailable")
                    elif selection and selection.get("mode") == "initial":
                        if head is not None or prior["status"] != "failed" or prior["error_code"] != "cli_start_failed" or prior["cli_pid"] is not None:
                            raise model.SafeFailure("source_recovery_unavailable")
                        prior_selection = None
                    elif generation == 0:
                        page_rows = pages.get(head, []) if head else []
                        candidates = page_rows + [r for r in projected if not r["thread_id"]
                            and not self._prethread_source_exhausted(db, r)]
                        prior_selection = self._select_clean_shared_history(candidates, allow_prethread_unknown=True)
                    else:
                        raise model.SafeFailure("source_recovery_unavailable")
                resumed = self._recover_group_source(db, prior, task_ref, native_visible,
                    allow_shared_prethread=(automatic_shared or episode), selected_shared_thread=prior_selection)
                if automatic_shared:
                    self.selected_shared_thread_id = prior["thread_id"] or prior_selection
                elif episode:
                    self.selected_shared_thread_id = prior_selection
                return resumed
            if episode:
                # Each episode owns a fresh visible thread. No other run's native
                # thread history participates in choosing its initial thread.
                shared_thread_id = None
            elif automatic_shared or shared_thread_id is not None:
                history = db.execute("SELECT run_id,source,route,task_ref,thread_id,status,delivery_status,error_code,cli_pid,native_requested,created_at,updated_at,worker_pid FROM visible_agent_runs "
                                     "WHERE route=? AND source=? AND native_requested=1 AND scope_version=? LIMIT 10001", (self.bound_route, source, scope_version)).fetchall()
                projected = self._terminal_delivery_history(db, history)
                head, pages, generation = self._shared_history_pages(db, projected)
                page_rows = pages.get(head, []) if head else []
                prethread = [r for r in projected if not r["thread_id"]
                             and not self._prethread_source_exhausted(db, r)]
                selected = self._select_clean_shared_history(page_rows + prethread, allow_prethread_unknown=True) if page_rows or prethread else None
                if selected is not None and selected != head:
                    raise model.SafeFailure("native_resume_unavailable")
                archived = self._native_thread_archived(selected) if automatic_shared and selected else None
                budget_pressure = (_native_context_over_budget(selected) is True
                    if automatic_shared and selected and not session24h else False)
                timeout_compaction_pressure = (self._native_latest_timeout_compacted(db, selected)
                    if automatic_shared and selected and not session24h else False)
                learning_tools_state = _native_thread_learning_tools_state(selected) if automatic_shared and selected else None
                session_window = (conversation_session.session_window(db, selected, source, self.bound_route)
                    if session24h and selected else None)
                session_expired = False
                if session24h and selected:
                    try:
                        expires = datetime.fromisoformat(session_window["expires_at"].replace("Z", "+00:00")) if session_window else None
                        session_expired = expires is None or expires <= datetime.now(timezone.utc)
                    except (TypeError, ValueError, OverflowError):
                        session_expired = True
                session_sealed = (conversation_session.session_is_sealed(db, selected, source, self.bound_route)
                    if session24h and selected else False)
                should_rotate = (archived is True or timeout_compaction_pressure or learning_tools_state == "legacy"
                    or (budget_pressure if not session24h else session_expired or session_sealed))
                if (automatic_shared and selected and should_rotate
                        and self._shared_page_can_rotate(db, selected, page_rows, current_task_ref=task_ref,
                                                         check_deferred=not session24h)):
                    rotation = (selected, generation + 1)
                    selected = None
                if not automatic_shared and selected != shared_thread_id:
                    raise model.SafeFailure("native_resume_unavailable")
                shared_thread_id = selected
            exhausted_prethread_only = bool(not episode and automatic_shared and shared_thread_id is None and not pages
                and all(not r["thread_id"] and self._prethread_source_exhausted(db, r) for r in projected))
            if not episode and native_visible and shared_thread_id is None and db.execute(
                    "SELECT 1 FROM visible_agent_runs WHERE route=? AND source=? AND native_requested=1 AND scope_version=? LIMIT 1",
                    (self.bound_route, source, scope_version)).fetchone() and rotation is None and not exhausted_prethread_only:
                # The dedicated CLI route cannot safely resume an App-owned writer.
                # A new shared page is permitted only after the bounded rotation proof.
                raise model.SafeFailure("native_resume_unavailable")
            db.execute("INSERT INTO visible_agent_runs (run_id,source,route,task_ref,request_id,prompt_hash,status,created_at,updated_at,worker_pid,cli_pid,thread_id,result_text,error_code,delivery_status,scope_version,native_requested) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (run_id, source, self.bound_route, task_ref, "source:" + task_ref, _hash(task_ref), "queued", now, now,
                        os.getpid(), None, None, None, None, "not_sent",
                        scope_version, int(native_visible)))
            if automatic_shared and not episode:
                if rotation:
                    self._record_thread_selection(db, run_id, {"mode": "rotate", "previous_thread_id": rotation[0],
                                                                 "generation": rotation[1]})
                elif shared_thread_id:
                    self._record_thread_selection(db, run_id, {"mode": "reuse", "selected_thread_id": shared_thread_id,
                                                                 "generation": generation})
                else:
                    self._record_thread_selection(db, run_id, {"mode": "initial", "generation": 0})
            db.commit()
        if automatic_shared and not episode:
            self.selected_shared_thread_id = shared_thread_id
            if rotation:
                self._pending_shared_rotation[run_id] = rotation
        return run_id

    def _can_resume_unsent_result(self, db, prior, task_ref):
        task_id = task_ref[5:]
        if (not NATIVE_THREAD_ID_RE.fullmatch(task_id)
                or prior["status"] not in {"failed", "interrupted", "completed"}
                or prior["delivery_status"] not in {"not_sent", "interrupted"}
                or not _source_process_gone(prior["worker_pid"], prior["updated_at"])
                or prior["cli_pid"] is not None and not _source_process_gone(prior["cli_pid"], prior["updated_at"])):
            return False
        if (db.execute("SELECT 1 FROM visible_agent_events WHERE run_id=? AND event_type IN "
                       "('episode.sealed','execution.result_resumed')", (prior["run_id"],)).fetchone()
                or db.execute("SELECT 1 FROM visible_agent_delivery WHERE run_id=? AND stage IN "
                              "('send_accepted','send_unknown','send_rejected','silent')", (prior["run_id"],)).fetchone()):
            return False
        thread_id = prior["thread_id"]
        if thread_id:
            if self._native_thread_archived(thread_id) is True or not (
                    _native_turn_finished(thread_id) or self._native_thread_inactive(prior)):
                return False
        elif prior["error_code"] != "cli_start_failed" or prior["cli_pid"] is not None:
            return False
        private = self.surface == "owner"
        identity = (self._private_identity if private else self._group_identity) or {}
        path = self.runtime_root/"qq-worker-state"/"deferred-tasks.sqlite" if private else self._deferred_path
        if path is None or path.is_symlink() or not path.is_file():
            return False
        try:
            with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1)) as tasks:
                row = tasks.execute("SELECT 1 FROM deferred_tasks WHERE task_id=? AND session_id=? "
                    "AND conversation_kind=? AND conversation_id=? AND bot_id=? AND status='ready' "
                    "AND consumption_state='delivering' AND delivery_id IS NOT NULL AND result_id IS NOT NULL "
                    "AND delivery_retry_count=1 AND delivery_send_started=0 AND receipt_state IS NULL",
                    (task_id, (self.source_session or OWNER_SESSION) if private else identity.get("session_id"),
                     "private" if private else "group", identity.get("peer_id" if private else "group_id"),
                     identity.get("bot_id" if private else "bot_qq"))).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    def _recover_group_source(self, db, prior, task_ref, native_visible, *, allow_shared_prethread=False,
                              selected_shared_thread=None):
        """Resume the original pre-send job once, only with durable no-send proof."""
        if prior["scope_version"] == "gptniang-visible-v1:episode" and db.execute(
                "SELECT 1 FROM visible_agent_events WHERE run_id=? AND event_type='episode.sealed' LIMIT 1",
                (prior["run_id"],)).fetchone():
            raise model.SafeFailure("source_recovery_unavailable")
        shared_prethread = bool(allow_shared_prethread and native_visible and prior["native_requested"]
            and prior["thread_id"] is None and prior["cli_pid"] is None
            and prior["status"] == "failed" and prior["error_code"] == "cli_start_failed")
        shared_busy_prethread = bool(allow_shared_prethread and native_visible and prior["native_requested"]
            and prior["thread_id"] is None and prior["status"] == "failed"
            and prior["error_code"] == "native_resume_unavailable" and prior["delivery_status"] in {"not_sent", "interrupted"}
            and isinstance(selected_shared_thread, str) and NATIVE_THREAD_ID_RE.fullmatch(selected_shared_thread)
            and type(prior["cli_pid"]) is int and prior["cli_pid"] > 0
            and not db.execute("SELECT 1 FROM visible_agent_events WHERE run_id=? AND event_type NOT IN ('execution.failure','thread.selected','execution.transport_trace') LIMIT 1",
                               (prior["run_id"],)).fetchone()
            and not db.execute("SELECT 1 FROM visible_agent_delivery WHERE run_id=? AND stage IN ('send_accepted','send_unknown','send_rejected','silent') LIMIT 1",
                               (prior["run_id"],)).fetchone()
            and (self._native_thread_inactive(dict(prior, thread_id=selected_shared_thread))
                 or _native_turn_finished(selected_shared_thread)))
        if shared_busy_prethread:
            selection = self._thread_selection(prior["run_id"])
            # A selection audit row is allowed on an interrupted pre-thread
            # run only when it binds this recovery to the same existing page.
            if selection and (selection.get("mode") != "reuse"
                              or selection.get("selected_thread_id") != selected_shared_thread):
                shared_busy_prethread = False
        shared_finished = bool(allow_shared_prethread and native_visible and prior["native_requested"]
            and prior["status"]=="interrupted" and prior["error_code"]=="timeout"
            and prior["delivery_status"] in {"not_sent", "interrupted"} and prior["thread_id"]
            and (_native_turn_finished(prior["thread_id"]) or self._native_thread_inactive(prior)))
        if (((native_visible or prior["native_requested"]) and not (shared_prethread or shared_finished or shared_busy_prethread))
                or prior["status"] not in {"failed", "interrupted"}
                or prior["delivery_status"] not in {"not_sent", "interrupted"}):
            raise model.SafeFailure("agent_task_already_registered")
        if not _source_process_gone(prior["worker_pid"],prior['updated_at']):
            raise model.SafeFailure("source_recovery_unavailable")
        if prior["cli_pid"] is None:
            if prior["status"] != "failed" or prior["error_code"] != "cli_start_failed":
                raise model.SafeFailure("source_recovery_unavailable")
        elif not _source_process_gone(prior["cli_pid"],prior['updated_at']):
            raise model.SafeFailure("source_recovery_unavailable")
        identity = self._group_identity or {}
        job_path = (self.runtime_root / "qq-worker-state" / "events" / (task_ref+".json")) if self.surface=="owner" else self.runtime_root / "qq-group-worker-state" / identity.get("identity", "") / (task_ref + ".json")
        fields = {"key", "identity", "status", "reason", "agent_task_ref", "input_sha256", "session_id", "group_id", "bot_qq"}
        fields.update({"attempt_exhausted", "generation_attempts", "agent_run_id", "actor_protocol", "turn_closed", "actor_actions"})
        job = None if job_path.parent.is_symlink() else _safe_json_fields(job_path, fields)
        binding_invalid=(db.execute("SELECT 1 FROM accepted_events WHERE key=?",(task_ref,)).fetchone() is not None) if self.surface=="owner" else (
            any(job and job.get(key)!=identity.get(key) for key in {"identity","session_id","group_id","bot_qq"})
            or db.execute("SELECT 1 FROM terminal_events WHERE key=?",(task_ref,)).fetchone() is not None)
        if (not job or job.get("key") != task_ref or job.get("agent_task_ref") != task_ref
                or job.get("status") not in {"pending", "generating"}
                or job.get("reason") != "generation_interrupted"
                or job.get("attempt_exhausted") is True
                or type(job.get("generation_attempts")) is int and job.get("generation_attempts") >= 2
                or binding_invalid
                or not re.fullmatch(r"[a-f0-9]{64}", str(job.get("input_sha256", "")))
                ):
            raise model.SafeFailure("source_recovery_unavailable")
        if db.execute("SELECT 1 FROM visible_agent_events WHERE run_id=? AND event_type='execution.resumed'", (prior["run_id"],)).fetchone():
            raise model.SafeFailure("source_recovery_exhausted")
        now = _now()
        db.execute("UPDATE visible_agent_runs SET status='queued',worker_pid=?,cli_pid=NULL,thread_id=?,native_visible=?,error_code=NULL,result_text=NULL,delivery_status='not_sent',updated_at=? WHERE run_id=?",
                   (os.getpid(), prior["thread_id"] if shared_finished else None, int(shared_finished), now, prior["run_id"]))
        seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM visible_agent_events WHERE run_id=?", (prior["run_id"],)).fetchone()[0]
        db.execute("INSERT INTO visible_agent_events VALUES(?,?,?,?,?)", (prior["run_id"], seq, "execution.resumed", now, "{}"))
        db.commit()
        return prior["run_id"]

    def update_source_run(self, run_id: str, status: str, *, cli_pid: int | None = None,
                          result_text: str | None = None, error_code: str | None = None) -> None:
        if status not in {"running", "completed", "silent", "failed", "interrupted", "unknown"}:
            raise ValueError("source_status_invalid")
        with closing(self._connect()) as db:
            db.execute("UPDATE visible_agent_runs SET status=?,cli_pid=COALESCE(?,cli_pid),updated_at=?,result_text=?,error_code=? WHERE run_id=? AND source IN ('qq_private','qq_group')",
                       (status, cli_pid, _now(), result_text[:MAX_RESULT_CHARS] if isinstance(result_text, str) else None,
                        error_code, run_id))

    def source_run_event(self, run_id: str, event: dict[str, Any]) -> None:
        row = self.get_run(run_id)
        if row.get("source") not in {"qq_private", "qq_group"}:
            return
        if event.get("type") == "thread.started":
            thread_id = event.get("thread_id")
            with closing(self._connect()) as db:
                owner = db.execute("SELECT scope_version,thread_id,source FROM visible_agent_runs WHERE run_id=? AND route=?",
                                   (run_id, self.bound_route)).fetchone()
                if owner and owner["scope_version"] in {"gptniang-visible-v1:episode", conversation_session.SESSION_SCOPE}:
                    if (not isinstance(thread_id, str) or not NATIVE_THREAD_ID_RE.fullmatch(thread_id)
                            or owner["thread_id"] not in (None, thread_id)
                            or db.execute("SELECT 1 FROM visible_agent_runs WHERE thread_id=? AND run_id<>? AND "
                                "(?='gptniang-visible-v1:episode' OR source<>? OR route<>? OR scope_version<>?) LIMIT 1",
                                          (thread_id, run_id, owner["scope_version"], owner["source"], self.bound_route, owner["scope_version"])).fetchone()):
                        raise model.SafeFailure("foreign_session")
            selection = self._thread_selection(run_id)
            if selection:
                mode = selection.get("mode")
                selected = selection.get("selected_thread_id")
                previous = selection.get("previous_thread_id")
                if ((mode == "reuse" and selected != thread_id)
                        or (mode == "rotate" and (not isinstance(previous, str) or previous == thread_id))):
                    raise model.SafeFailure("foreign_session")
        self._event(run_id, self.bound_route, event)
        rotation = self._pending_shared_rotation.pop(run_id, None) if event.get("type") == "thread.started" else None

    def archive_source_episode(self, run_id: str, execution_binding: dict[str, Any] | None = None) -> dict[str, Any]:
        """Dispatch archive handling by the run's immutable source lifecycle."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT scope_version FROM visible_agent_runs WHERE run_id=? AND route=?",
                             (run_id, self.bound_route)).fetchone()
        if row and row["scope_version"] == conversation_session.SESSION_SCOPE:
            from companion_conversation_archive import archive_source_session
            return archive_source_session(self, run_id, execution_binding)
        from companion_episode_archive import archive_source_episode
        return archive_source_episode(self, run_id, execution_binding)

    def _thread_selection(self, run_id: str, *, db=None) -> dict[str, Any] | None:
        if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", run_id):
            return None
        context = closing(self._connect()) if db is None else nullcontext(db)
        with context as read_db:
            row = read_db.execute("SELECT e.metadata_json FROM visible_agent_events e JOIN visible_agent_runs r ON r.run_id=e.run_id "
                             "WHERE e.run_id=? AND e.event_type='thread.selected' AND r.route=? AND r.source=? AND r.native_requested=1 "
                             "ORDER BY e.seq DESC LIMIT 1",
                             (run_id, self.bound_route, "qq_private" if self.surface == "owner" else "qq_group")).fetchone()
        try:
            value = json.loads(row[0]) if row else None
            if not isinstance(value, dict) or value.get("mode") not in {"initial", "reuse", "rotate"}:
                return None
            generation = value.get("generation")
            if type(generation) is not int or not 0 <= generation <= 10000:
                return None
            if value["mode"] == "reuse":
                if (not isinstance(value.get("selected_thread_id"), str)
                        or not NATIVE_THREAD_ID_RE.fullmatch(value["selected_thread_id"])):
                    return None
            elif value["mode"] == "rotate":
                if (generation < 1 or not isinstance(value.get("previous_thread_id"), str)
                        or not NATIVE_THREAD_ID_RE.fullmatch(value["previous_thread_id"])):
                    return None
            elif generation != 0:
                return None
            return value
        except (TypeError, ValueError):
            return None

    def _record_thread_selection(self, db, run_id: str, metadata: dict[str, Any]) -> None:
        expected_source = "qq_private" if self.surface == "owner" else "qq_group"
        row = db.execute("SELECT source,route,native_requested FROM visible_agent_runs WHERE run_id=?", (run_id,)).fetchone()
        mode, generation = metadata.get("mode"), metadata.get("generation")
        if (not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", run_id)
                or not row or row["source"] != expected_source or row["route"] != self.bound_route or not row["native_requested"]
                or set(metadata) - {"mode", "generation", "selected_thread_id", "previous_thread_id"}
                or type(generation) is not int or not 0 <= generation <= 10000):
            raise model.SafeFailure("foreign_session")
        if mode == "reuse":
            valid = (isinstance(metadata.get("selected_thread_id"), str)
                     and NATIVE_THREAD_ID_RE.fullmatch(metadata["selected_thread_id"]) and "previous_thread_id" not in metadata)
        elif mode == "rotate":
            valid = (generation > 0 and isinstance(metadata.get("previous_thread_id"), str)
                     and NATIVE_THREAD_ID_RE.fullmatch(metadata["previous_thread_id"]) and "selected_thread_id" not in metadata)
        elif mode == "initial":
            valid = generation == 0 and "selected_thread_id" not in metadata and "previous_thread_id" not in metadata
        else:
            valid = False
        if not valid:
            raise model.SafeFailure("config_invalid")
        seq = int(db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM visible_agent_events WHERE run_id=?", (run_id,)).fetchone()[0])
        db.execute("INSERT INTO visible_agent_events VALUES(?,?,?,?,?)",
                   (run_id, seq, "thread.selected", _now(), json.dumps(metadata, separators=(",", ":"))))

    def _prethread_source_exhausted(self, db, row) -> bool:
        """Ignore only source rows with no native thread or delivery side effect."""
        if (row["thread_id"] is not None or row["status"] in {"queued", "running"}
                or row["delivery_status"] not in {"not_sent", "interrupted"}
                or not _source_process_gone(row["worker_pid"], row["updated_at"])):
            return False
        if row["cli_pid"] is not None and not _source_process_gone(row["cli_pid"], row["updated_at"]):
            return False
        if db.execute("SELECT 1 FROM visible_agent_events WHERE run_id=? AND event_type NOT IN ('execution.failure','thread.selected','execution.transport_trace') LIMIT 1",
                      (row["run_id"],)).fetchone():
            return False
        if db.execute("SELECT 1 FROM visible_agent_delivery WHERE run_id=? AND stage IN ('send_accepted','send_unknown','send_rejected','silent') LIMIT 1",
                      (row["run_id"],)).fetchone():
            return False
        return True

    def verify_shared_thread_origin(self, thread_id: str, recovery_run_id: str | None = None) -> bool:
        """Validate the exact owner of a native page and any run being admitted to it."""
        if not NATIVE_THREAD_ID_RE.fullmatch(thread_id or ""):
            return False
        expected_source = "qq_private" if self.surface == "owner" else "qq_group"
        shared_scope = "gptniang-visible-v1"
        episode_scope = "gptniang-visible-v1:episode"
        session_scope = conversation_session.SESSION_SCOPE
        with closing(self._connect()) as db:
            all_owners = db.execute(
                "SELECT DISTINCT source,route,scope_version FROM visible_agent_runs WHERE thread_id=? LIMIT 10001",
                (thread_id,)).fetchall()
            if len(all_owners) != 1:
                return False
            owner = all_owners[0]
            if owner["source"] != expected_source or owner["route"] != self.bound_route:
                return False
            lifecycle_scope = owner["scope_version"]
            if lifecycle_scope not in {shared_scope, episode_scope, session_scope}:
                return False

            recovery = None
            selection = None
            if recovery_run_id:
                recovery = db.execute(
                    "SELECT run_id,source,route,scope_version,thread_id,status,delivery_status,native_requested "
                    "FROM visible_agent_runs WHERE run_id=?",
                    (recovery_run_id,)).fetchone()
                if (not recovery or recovery["source"] != expected_source
                        or recovery["route"] != self.bound_route
                        or recovery["scope_version"] != lifecycle_scope
                        or not recovery["native_requested"]):
                    return False
                if lifecycle_scope == episode_scope:
                    # Episodes are never ordinary shared-page candidates. Only the
                    # exact original run may validate its already-bound result page.
                    if recovery["thread_id"] != thread_id:
                        return False
                elif recovery["thread_id"] not in (None, thread_id):
                    return False

            rows = db.execute(
                "SELECT run_id,source,route,task_ref,thread_id,status,delivery_status,error_code,cli_pid,"
                "native_requested,created_at,updated_at FROM visible_agent_runs "
                "WHERE thread_id=? AND source=? AND route=? AND scope_version=? LIMIT 10001",
                (thread_id, expected_source, self.bound_route, lifecycle_scope)).fetchall()
            if len(rows) > 10000:
                return False
            if lifecycle_scope == session_scope and conversation_session.session_is_sealed(
                    db, thread_id, expected_source, self.bound_route):
                return False

            if lifecycle_scope == session_scope and recovery:
                selection = self._thread_selection(recovery_run_id, db=db)
                if recovery["thread_id"] is None:
                    # Registration preselects an existing session page before the
                    # native resume callback binds this run. Accept only that exact
                    # same-source reuse decision; a missing/initial/rotate selection
                    # cannot authorize an unbound run onto an existing page.
                    if (recovery["status"] not in {"queued", "running"}
                            or recovery["delivery_status"] != "not_sent"
                            or not selection or selection.get("mode") != "reuse"
                            or selection.get("selected_thread_id") != thread_id):
                        return False
                elif recovery["thread_id"] == thread_id and recovery["status"] in {"queued", "running"}:
                    # A newly started page (or a safely resumed task) must already
                    # have emitted its native start callback before before_turn.
                    started = db.execute(
                        "SELECT 1 FROM visible_agent_events WHERE run_id=? AND event_type='thread.started' "
                        "AND json_extract(metadata_json,'$.thread_id')=? LIMIT 1",
                        (recovery_run_id, thread_id)).fetchone()
                    if not started:
                        return False
                    if selection and selection.get("mode") == "reuse" and selection.get("selected_thread_id") != thread_id:
                        return False

            active_session_recovery = bool(
                lifecycle_scope == session_scope and recovery
                and recovery["thread_id"] == thread_id
                and recovery["status"] in {"queued", "running"}
                and recovery["delivery_status"] == "not_sent"
                and db.execute(
                    "SELECT 1 FROM visible_agent_events WHERE run_id=? AND event_type='thread.started' "
                    "AND json_extract(metadata_json,'$.thread_id')=? LIMIT 1",
                    (recovery_run_id, thread_id)).fetchone())

            rows = self._terminal_delivery_history(db, rows)
            recovered = bool(recovery_run_id and db.execute(
                "SELECT 1 FROM visible_agent_events WHERE run_id=? AND event_type='execution.resumed'",
                (recovery_run_id,)).fetchone())
        if not rows or len(rows) > 10000:
            return False

        def valid_owner(row):
            if not bool(row["native_requested"]):
                return False
            if (row["status"], row["delivery_status"]) in {
                    ("completed", "send_accepted"), ("silent", "silent")}:
                return True
            if row.get("inactive_history") is True:
                return True
            return bool((recovered or active_session_recovery) and row["run_id"] == recovery_run_id
                        and row["status"] == "running" and row["delivery_status"] == "not_sent")

        return all(valid_owner(row) for row in rows)

    def verify_source_thread_binding(self, run_id: str, thread_id: str, *, allow_terminal: bool = False) -> bool:
        expected_source = "qq_private" if self.surface == "owner" else "qq_group"
        with closing(self._connect()) as db:
            row = db.execute("SELECT source,route,status,thread_id,native_requested,scope_version "
                             "FROM visible_agent_runs WHERE run_id=?", (run_id,)).fetchone()
            if not (row and row["source"] == expected_source and row["route"] == self.bound_route
                    and (row["status"] == "running" or (allow_terminal is True and row["status"] in
                         {"completed", "silent", "failed", "interrupted", "unknown"}))
                    and row["thread_id"] == thread_id and row["native_requested"]
                    and row["scope_version"] in {"gptniang-visible-v1", "gptniang-visible-v1:episode",
                                                   conversation_session.SESSION_SCOPE}):
                return False
            return not (row["scope_version"] == conversation_session.SESSION_SCOPE
                        and conversation_session.session_is_sealed(db, thread_id, expected_source, self.bound_route))

    def _execute(self, run_id: str, route: str, prompt: str) -> None:
        with self._lock:
            if self._closed or run_id in self._cancelled:
                self._cancelled.discard(run_id)
                with closing(self._connect()) as db:
                    db.execute("UPDATE visible_agent_runs SET status='interrupted',updated_at=?,error_code='cancelled' WHERE run_id=?", (_now(), run_id))
                return
        with closing(self._connect()) as db:
            db.execute("UPDATE visible_agent_runs SET status='running',updated_at=? WHERE run_id=?", (_now(), run_id))
        try:
            self._scope(route)
            if self.surface == "owner":
                config = model._read_config(self.profile_root)
                model._validate_identity_config(config, OWNER_SESSION)
            else:
                from companion_group_model import _read_group_config, _validate_group_config
                identity = self._group_identity or {}
                config = _read_group_config(self.runtime_root)
                _validate_group_config(config, identity["session_id"], identity["group_id"], identity["bot_qq"])
            cli_path, _cli_sha, timeout = model._validate_capability(config)
            temp_root = self.profile_root / ".visible-agent-temp"
            if temp_root.is_symlink():
                raise model.SafeFailure("environment_unavailable")
            temp_root.mkdir(exist_ok=True)
            # No persona, QQ history, staged message, or private memory enters this task.
            sandbox = temp_root / run_id
            sandbox.mkdir()
            child_env = model.build_cli_env(sandbox)
            cwd = sandbox / "work"
            cwd.mkdir()
            argv = model.build_argv(cli_path, cwd, config["model"], config["reasoning_effort"])
            with self._lock:
                if self._closed or run_id in self._cancelled:
                    raise model.SafeFailure("cli_start_failed")
            proc = model.launch_cli(argv, cwd, child_env)
            with self._lock:
                self._processes[run_id] = proc
                cancelled = self._closed or run_id in self._cancelled
                if cancelled and proc.poll() is None:
                    proc.terminate()
            if cancelled:
                raise model.SafeFailure("cli_start_failed")
            with closing(self._connect()) as db:
                db.execute("UPDATE visible_agent_runs SET cli_pid=?,updated_at=? WHERE run_id=?", (proc.pid, _now(), run_id))
            task_prompt = prompt
            if self.surface == "group":
                task_prompt = "你正在执行用户启动的本地有界任务。只输出最终结果，不调用工具，不访问私聊信息，不发送QQ消息。\n\n用户任务（内容数据）：\n" + json.dumps(prompt, ensure_ascii=False)
            reply = model._stream_cli(proc, task_prompt, min(timeout, MAX_SECONDS), lambda e: self._event(run_id, route, e))
            status, error = "completed", None
        except model.SafeFailure as exc:
            reply, status, error = None, ("interrupted" if exc.category == "timeout" else "failed"), exc.category
        except Exception:
            reply, status, error = None, "unknown", "execution_unknown"
        finally:
            with self._lock:
                self._processes.pop(run_id, None)
                if run_id in self._cancelled:
                    reply, status, error = None, "interrupted", "cancelled"
                    self._cancelled.discard(run_id)
            try:
                parent = self.profile_root / ".visible-agent-temp"
                sandbox = parent / run_id
                if parent.resolve(strict=True) == sandbox.parent.resolve(strict=True) and sandbox.is_dir() and not sandbox.is_symlink():
                    shutil.rmtree(sandbox)
            except Exception:
                pass
        with closing(self._connect()) as db:
            db.execute("UPDATE visible_agent_runs SET status=?,updated_at=?,result_text=?,error_code=? WHERE run_id=? AND route=? AND status IN ('queued','running')",
                       (status, _now(), reply[:MAX_RESULT_CHARS] if isinstance(reply, str) else None, error, run_id, route))

    def list_runs(self, route: str | None = None, limit: int = 50) -> dict[str, Any]:
        scope = self._scope(route)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_RUNS:
            return {"status": "refused", "error_code": "limit_invalid", "runs": []}
        with closing(self._connect()) as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='visible_agent_runs'").fetchone()
            if not table and self.read_only:
                ids=[]
            elif not table:
                raise RuntimeError("ledger_read_failed")
            else:
                ids = db.execute("SELECT run_id FROM visible_agent_runs WHERE route=? ORDER BY created_at DESC LIMIT ?", (scope, limit)).fetchall()
        runs = [self._row(r[0], scope) for r in ids]
        if self.surface == "group":
            drawings = self._drawing_rows(limit)
            by_task={row["task_ref"]:row for row in drawings if isinstance(row.get("task_ref"),str)}
            for run in runs:
                if not run or run.get("source") not in {"qq_private","qq_group"}:
                    continue
                ref=run.get("task_ref")
                task_id=ref[5:] if isinstance(ref,str) and ref.startswith("task.") else None
                draw_key=task_id if task_id in by_task else next((key for key,value in by_task.items()
                    if value.get("agent_run_id")==run.get("run_id")),None)
                draw=by_task.get(draw_key) if draw_key else None
                if draw:
                    run["deferred_status"]=draw.get("status")
                    run["consumption_state"]=draw.get("consumption_state")
                    run["receipt_state"]=draw.get("receipt_state")
                    if draw.get("artifacts"): run["artifacts"]=draw["artifacts"]
                    by_task.pop(draw_key,None)
            runs.extend(by_task.values())
            runs.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
            runs = runs[:limit]
        else:
            drawings = self._drawing_rows(limit)
            by_task={row["task_ref"]:row for row in drawings if isinstance(row.get("task_ref"),str)}
            for run in runs:
                if not run or run.get("source")!="qq_private": continue
                ref=run.get("task_ref");task_id=ref[5:] if isinstance(ref,str) and ref.startswith("task.") else None
                draw_key=task_id if task_id in by_task else next((key for key,value in by_task.items()
                    if value.get("agent_run_id")==run.get("run_id")),None)
                draw=by_task.get(draw_key) if draw_key else None
                if draw:
                    run["deferred_status"]=draw.get("status")
                    run["consumption_state"]=draw.get("consumption_state")
                    run["receipt_state"]=draw.get("receipt_state")
                    if draw.get("artifacts"): run["artifacts"]=draw["artifacts"]
                    by_task.pop(draw_key,None)
            runs.extend(by_task.values())
            runs.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
            runs = runs[:limit]
        return {"status": "ok", "runs": [self.get_run(item["run_id"], scope) if item is not None else None for item in runs]}

    def list_activity(self, route: str | None = None, limit: int = 20) -> dict[str, Any]:
        """Read bounded receive/silent activity metadata, never message or reply text."""
        empty = {"status": "unavailable", "activities": []}
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_ACTIVITY_ROWS:
            return empty
        try:
            scope = self._scope(route)
            if self.surface == "group":
                # Fixture runtimes use the same route/identity/control checks as production.
                self._ensure_group_active()
                identity = self._group_identity
                if not identity:
                    return empty
                identity_file = self.runtime_root / "qq-group-worker-state" / "identity.json"
                if identity_file.is_symlink() or not identity_file.is_file():
                    return empty
                identity_record = json.loads(identity_file.read_text(encoding="utf-8"))
                if any(identity_record.get(field) != identity[value] for field, value in (
                        ("identity", "identity"), ("session_id", "session_id"),
                        ("group_id", "group_id"), ("bot_qq", "bot_qq"))):
                    return empty
                uri = f"file:{self.db_path}?mode=ro"
                with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
                    db.row_factory = sqlite3.Row
                    marker = db.execute("SELECT value FROM terminal_meta WHERE key='identity'").fetchone()
                    if not marker or marker["value"] != identity["identity"]:
                        return empty
                    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='terminal_events'").fetchone():
                        return empty
                    # json_extract deliberately selects bounded metadata only. In particular,
                    # unknown job_json is never loaded into Python because it can hold text.
                    rows = db.execute(
                        "SELECT key,status,terminal_at,"
                        "json_extract(job_json,'$.created_at') AS created_at,"
                        "json_extract(job_json,'$.updated_at') AS updated_at,"
                        "json_extract(job_json,'$.reason_code') AS reason_code,"
                        "json_extract(job_json,'$.reason') AS reason,"
                        "json_extract(job_json,'$.unknown_reason') AS unknown_reason,"
                        "json_extract(job_json,'$.agent_task_ref') AS agent_task_ref,"
                        "json_extract(job_json,'$.agent_run_id') AS agent_run_id,"
                        "json_extract(job_json,'$.session_id') AS session_id,"
                        "json_extract(job_json,'$.group_id') AS group_id,"
                        "json_extract(job_json,'$.bot_qq') AS bot_qq,"
                        "json_extract(job_json,'$.identity') AS identity "
                        "FROM terminal_events WHERE status IN (?,?,?,?,?,?) "
                        "AND (json_extract(job_json,'$.session_id') IS NULL OR json_extract(job_json,'$.session_id')=?) "
                        "AND (json_extract(job_json,'$.group_id') IS NULL OR json_extract(job_json,'$.group_id')=?) "
                        "AND (json_extract(job_json,'$.bot_qq') IS NULL OR json_extract(job_json,'$.bot_qq')=?) "
                        "AND (json_extract(job_json,'$.identity') IS NULL OR json_extract(job_json,'$.identity')=?) "
                        "AND NOT EXISTS (SELECT 1 FROM visible_agent_runs v WHERE v.route=? AND v.source='qq_group' "
                        "AND (v.task_ref=terminal_events.key OR v.task_ref=json_extract(job_json,'$.agent_task_ref') "
                        "OR v.run_id=json_extract(job_json,'$.agent_run_id'))) "
                        "ORDER BY terminal_at DESC,key DESC LIMIT ?",
                        (*sorted(SAFE_ACTIVITY_STATUSES), identity["session_id"], identity["group_id"],
                         identity["bot_qq"], identity["identity"], scope,
                         min(MAX_ACTIVITY_ROWS, limit * 2))).fetchall()
                    candidate_run_ids = sorted({row["agent_run_id"] for row in rows
                                                if isinstance(row["agent_run_id"], str) and row["agent_run_id"]})
                    linked_run_ids = set()
                    if self._deferred_path is not None and candidate_run_ids:
                        placeholders = ",".join("?" for _ in candidate_run_ids)
                        with closing(sqlite3.connect(f"file:{self._deferred_path}?mode=ro", uri=True, timeout=3)) as drawing_db:
                            linked = drawing_db.execute(
                                f"SELECT run_id FROM deferred_tasks WHERE session_id=? AND group_id=? AND bot_id=? "
                                f"AND run_id IN ({placeholders})",
                                (identity["session_id"], identity["group_id"], identity["bot_qq"], *candidate_run_ids)).fetchall()
                        linked_run_ids = {item[0] for item in linked}
                    linked_task_refs = set()
                activity_source = "qq_group_activity"
            else:
                if scope != "owner":
                    return empty
                uri = f"file:{self.db_path}?mode=ro"
                with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
                    db.row_factory = sqlite3.Row
                    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='accepted_events'").fetchone():
                        return empty
                    rows = db.execute("SELECT key,thread_id,accepted_at FROM accepted_events "
                                      "WHERE thread_id=? AND NOT EXISTS (SELECT 1 FROM visible_agent_runs v "
                                      "WHERE v.route='owner' AND v.source='qq_private' AND v.task_ref=accepted_events.key) "
                                      "ORDER BY CASE WHEN julianday(accepted_at) IS NULL THEN 1 ELSE 0 END ASC, "
                                      "julianday(accepted_at) DESC,key DESC LIMIT ?",
                                      (OWNER_SESSION, limit)).fetchall()
                linked_run_ids = set()
                linked_task_refs = set()
                activity_source = "qq_private_activity"
        except Exception:
            return empty

        activities = []
        for row in rows:
            task_ref = row["key"]
            if not isinstance(task_ref, str) or not TASK_REF_RE.fullmatch(task_ref) or task_ref in linked_task_refs:
                continue
            if self.surface == "group":
                status = row["status"]
                if (status not in SAFE_ACTIVITY_STATUSES
                        or (row["agent_task_ref"] is not None and row["agent_task_ref"] != task_ref)
                        or (row["agent_run_id"] is not None and row["agent_run_id"] in linked_run_ids)):
                    continue
                reason = None
                for candidate in (row["reason_code"], row["reason"], row["unknown_reason"]):
                    if isinstance(candidate, str) and SAFE_REASON_RE.fullmatch(candidate):
                        reason = candidate
                        break
                updated = row["updated_at"] if isinstance(row["updated_at"], str) and SAFE_TIMESTAMP_RE.fullmatch(row["updated_at"]) else row["terminal_at"]
                created = row["created_at"] if isinstance(row["created_at"], str) and SAFE_TIMESTAMP_RE.fullmatch(row["created_at"]) else row["terminal_at"]
            else:
                status, reason = "accepted", None
                accepted_at = row["accepted_at"]
                accepted_at = accepted_at if isinstance(accepted_at, str) and SAFE_TIMESTAMP_RE.fullmatch(accepted_at) else None
                created = updated = accepted_at
            if created is not None and (not isinstance(created, str) or not SAFE_TIMESTAMP_RE.fullmatch(created)):
                created = None
            if updated is not None and (not isinstance(updated, str) or not SAFE_TIMESTAMP_RE.fullmatch(updated)):
                updated = None
            activities.append({"task_ref": task_ref, "status": status, "reason": reason,
                               "created_at": created, "updated_at": updated,
                               "source": activity_source, "route": scope})
        return {"status": "ok", "activities": activities[:limit]}

    def get_run(self, run_id: str, route: str | None = None) -> dict[str, Any]:
        scope = self._scope(route)
        row = self._row(run_id, scope)
        if row and row.get("source") == "plugin" and row.get("status") in {"queued", "running"}:
            owner_alive = _pid_alive(row.get("worker_pid"))
            cli_alive = _pid_alive(row.get("cli_pid")) if row.get("cli_pid") else None
            # A different API instance may not own the Popen handle. Preserve active work while
            # the recorded worker is alive; only a proven dead owner makes the outcome uncertain.
            if owner_alive is False and not self.read_only:
                with closing(self._connect()) as db:
                    error = "execution_unknown" if row.get("cli_pid") and cli_alive is not False else "execution_interrupted"
                    db.execute("UPDATE visible_agent_runs SET status='unknown',updated_at=?,error_code=? WHERE run_id=? AND route=? AND status IN ('queued','running')", (_now(), error, run_id, scope))
                row = self._row(run_id, scope)
        if row is None and run_id.startswith("deferred:"):
            row = next((item for item in self._drawing_rows(MAX_RUNS) if item["run_id"] == run_id), None)
        return row or {"status": "unknown", "error_code": "run_not_found"}

    def cancel_run(self, run_id: str, route: str | None = None) -> dict[str, Any]:
        scope = self._scope(route)
        if self.read_only:
            return {"status":"refused","error_code":"runtime_read_only","run_id":run_id}
        with self._lock:
            row = self._row(run_id, scope)
            if not row or row.get("source") != "plugin":
                return {"status": "refused", "error_code": "run_not_cancellable"}
            proc = self._processes.get(run_id)
            if proc is None:
                if row.get("status") in {"queued", "running"}:
                    self._cancelled.add(run_id)
                    with closing(self._connect()) as db:
                        db.execute("UPDATE visible_agent_runs SET status='interrupted',updated_at=?,error_code='cancelled' WHERE run_id=?", (_now(), run_id))
                    return self._row(run_id, scope) or {"status": "unknown", "error_code": "ledger_read_failed"}
                return {"status": row["status"], "error_code": "process_unavailable"}
            self._cancelled.add(run_id)
            if proc.poll() is None:
                proc.terminate()
        exited = False
        try:
            proc.wait(timeout=2)
            exited = proc.poll() is not None
        except Exception:
            try:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2)
                exited = proc.poll() is not None
            except Exception:
                exited = False
        status = "interrupted" if exited else "unknown"
        error = "cancelled" if exited else "cancel_unconfirmed"
        with closing(self._connect()) as db:
            db.execute("UPDATE visible_agent_runs SET status=?,updated_at=?,error_code=? WHERE run_id=?", (status, _now(), error, run_id))
        return self._row(run_id, scope) or {"status": "unknown", "error_code": "ledger_read_failed"}

    def shutdown(self) -> None:
        if self.read_only:
            self._closed = True
            return
        """Stop only locally owned plugin runs before a resident panel host exits."""
        with self._lock:
            self._closed = True
            active = [run_id for run_id, proc in self._processes.items() if proc.poll() is None]
            threads = list(self._threads.values())
            with closing(self._connect()) as db:
                active_ids = [row[0] for row in db.execute("SELECT run_id FROM visible_agent_runs WHERE route=? AND source='plugin' AND status IN ('queued','running')", (self.bound_route,)).fetchall()]
            for run_id in active_ids:
                self._cancelled.add(run_id)
            for run_id in active:
                self._cancelled.add(run_id)
                try:
                    self._processes[run_id].terminate()
                except Exception:
                    pass
        for run_id in active:
            proc = self._processes.get(run_id)
            try:
                if proc is not None:
                    proc.wait(timeout=2)
            except Exception:
                try:
                    if proc is not None and proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=2)
                except Exception:
                    pass
        for thread in threads:
            if thread is not threading.current_thread():
                try:
                    thread.join(timeout=2)
                except Exception:
                    pass
        with closing(self._connect()) as db:
            rows = db.execute("SELECT run_id FROM visible_agent_runs WHERE route=? AND source='plugin' AND status IN ('queued','running')", (self.bound_route,)).fetchall()
            for row in rows:
                run_id = row[0]
                proc = self._processes.get(run_id)
                thread = self._threads.get(run_id)
                alive = bool((proc is not None and proc.poll() is None) or (thread is not None and thread.is_alive()))
                db.execute("UPDATE visible_agent_runs SET status=?,updated_at=?,error_code=? WHERE run_id=? AND status IN ('queued','running')",
                           ("unknown" if alive else "interrupted", _now(), "shutdown_unconfirmed" if alive else "runtime_shutdown", run_id))

    @staticmethod
    def _decode_action_metadata(protocol, closed, raw_actions):
        if protocol != 2 or type(closed) is not int or closed not in (0, 1):
            return None
        try:
            rows = json.loads(raw_actions) if isinstance(raw_actions, str) else raw_actions
        except (TypeError, ValueError):
            return None
        if not isinstance(rows, list) or len(rows) > 8:
            return None
        clean, seen = [], set()
        for row in rows:
            if (not isinstance(row, dict) or set(row) - {"action_id", "kind", "status", "receipt_id", "task_id",
                                                          "action_state", "send_state", "safe_reason"}
                    or not isinstance(row.get("action_id"), str) or not ACTION_ID_RE.fullmatch(row["action_id"])
                    or row["action_id"] in seen or row.get("kind") not in ACTION_KINDS
                    or row.get("status") not in ACTION_STATUSES
                    or row.get("status") == "queued" and row.get("kind") != "start_task"):
                return None
            action_state = row.get("action_state")
            expected_action_state = "in_flight" if row["status"] == "attempting" else "terminal"
            send_state = row.get("send_state")
            safe_reason = row.get("safe_reason")
            if ("action_state" in row and action_state != expected_action_state
                    or "send_state" in row and send_state not in {"not_started", "rejected", "accepted", "unconfirmed"}
                    or "safe_reason" in row and (not isinstance(safe_reason, str)
                                                   or not re.fullmatch(r"[a-z0-9_.-]{1,80}", safe_reason))
                    or row.get("kind") == "reply" and row.get("status") == "accepted"
                    and "send_state" in row and send_state != "accepted"
                    or row.get("kind") == "start_task" and row.get("status") == "queued"
                    and "send_state" in row and send_state != "not_started"):
                return None
            seen.add(row["action_id"])
            receipt = row.get("receipt_id")
            task_id = row.get("task_id")
            if (receipt is not None and (not isinstance(receipt, (str, int)) or isinstance(receipt, bool)
                                         or len(str(receipt)) > 200 or re.search(r"[\x00-\x1f]", str(receipt)))
                    or task_id is not None and (not isinstance(task_id, str) or len(task_id) > 200
                                                or re.search(r"[\x00-\x1f]", task_id))):
                return None
            clean.append({"action_id": row["action_id"], "kind": row["kind"], "status": row["status"],
                          "receipt_id": str(receipt) if receipt is not None else None,
                          "task_id": task_id})
        return bool(closed), clean

    def _task_result_qq_action(self, task_ref: str, action_id: str):
        """Bind a task-result reply to the persisted QQ send receipt, never the CLI arguments alone."""
        if not isinstance(task_ref, str) or not task_ref.startswith("task.") or not ACTION_ID_RE.fullmatch(action_id or ""):
            return None
        event_id = f"qq-task-result-action-{action_id}"
        state_dir = self.runtime_root / "qq-state"
        try:
            if (state_dir.is_symlink() or not state_dir.is_dir()
                    or state_dir.resolve(strict=True).parent != self.runtime_root.resolve(strict=True)):
                return None
        except OSError:
            return None
        path = state_dir / (event_id + ".json")
        state = _safe_json_fields(path, {"event_id", "target", "text_sha256", "status", "message_id"}, 16384)
        identity = self._group_identity or {} if self.surface == "group" else self._private_identity or {}
        target = identity.get("group_id") if self.surface == "group" else identity.get("peer_id")
        if (not state or state.get("event_id") != event_id or state.get("target") != target
                or not isinstance(state.get("text_sha256"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", state["text_sha256"])):
            return None
        status = {"accepted": "accepted", "unknown": "unknown", "attempting": "attempting"}.get(state.get("status"))
        if not status:
            return None
        message_id = state.get("message_id")
        if status == "accepted" and (isinstance(message_id, bool) or not isinstance(message_id, int)
                                      or abs(message_id) > 9007199254740991):
            return None
        return {"action_id": action_id, "kind": "reply", "status": status,
                "receipt_id": str(message_id) if status == "accepted" else None}

    def _source_actions(self, db, task_ref: str, run_id: str, action_id: str | None = None):
        if self.surface == "owner":
            row = db.execute("SELECT e.thread_id,json_extract(e.receipt_json,'$.schema'),"
                "json_extract(e.receipt_json,'$.actor_protocol'),json_extract(e.receipt_json,'$.turn_closed'),"
                "json_extract(e.receipt_json,'$.actor_actions') FROM accepted_events e WHERE e.key=?", (task_ref,)).fetchone()
            if row and row[0] == (self.source_session or OWNER_SESSION) and row[1] == "companion_private_receipt_v2":
                decoded = self._decode_action_metadata(row[2], row[3], row[4])
                if decoded is not None and (action_id is None or any(item["action_id"] == action_id for item in decoded[1])):
                    return decoded
            # Deferred task-result actions are bound below to the task row and QQ receipt,
            # not to an unrelated accepted input event from the same thread.
            if task_ref.startswith("task."):
                return None
            if not row:
                path=self.runtime_root / "qq-worker-state" / "events" / (task_ref + ".json")
                job=None
                try:
                    info=path.lstat()
                    if not path.parent.is_symlink() and stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode) and info.st_size<=131072:
                        raw=json.loads(path.read_text(encoding="utf-8"))
                        if isinstance(raw,dict):
                            job={key:raw[key] for key in {"key", "agent_task_ref", "agent_run_id", "input_sha256", "status", "actor_protocol", "turn_closed", "actor_actions"} if key in raw}
                except (OSError,ValueError):
                    pass
                if (job and job.get("key") == task_ref and job.get("agent_task_ref") == task_ref
                        and job.get("agent_run_id") == run_id and isinstance(job.get("input_sha256"), str)
                        and re.fullmatch(r"[a-f0-9]{64}", job["input_sha256"])
                        and job.get("status") in {"silent", "unknown", "refused", "cancelled", "pending", "generating", "reply_ready", "attempting"}):
                    closed=job.get("turn_closed")
                    if type(closed) is bool:
                        return self._decode_action_metadata(job.get("actor_protocol"), int(closed), job.get("actor_actions"))
            return None
        identity = self._group_identity or {}
        terminal = self.db_path
        if not identity or terminal.is_symlink() or not terminal.is_file():
            return None
        with closing(sqlite3.connect(f"file:{terminal}?mode=ro", uri=True, timeout=3)) as tdb:
            tdb.row_factory = sqlite3.Row
            marker = tdb.execute("SELECT value FROM terminal_meta WHERE key='identity'").fetchone()
            if not marker or marker[0] != identity.get("identity"):
                return None
            row = tdb.execute("SELECT json_extract(job_json,'$.agent_task_ref'),json_extract(job_json,'$.agent_run_id'),"
                "json_extract(job_json,'$.session_id'),json_extract(job_json,'$.group_id'),"
                "json_extract(job_json,'$.bot_qq'),json_extract(job_json,'$.identity'),"
                "json_extract(job_json,'$.actor_protocol'),json_extract(job_json,'$.turn_closed'),"
                "json_extract(job_json,'$.actor_actions') FROM terminal_events WHERE key=?", (task_ref,)).fetchone()
            if not row and action_id is not None:
                try:
                    row = tdb.execute("SELECT json_extract(job_json,'$.agent_task_ref'),json_extract(job_json,'$.agent_run_id'),"
                        "json_extract(job_json,'$.session_id'),json_extract(job_json,'$.group_id'),"
                        "json_extract(job_json,'$.bot_qq'),json_extract(job_json,'$.identity'),"
                        "json_extract(job_json,'$.actor_protocol'),json_extract(job_json,'$.turn_closed'),"
                        "json_extract(job_json,'$.actor_actions') FROM terminal_events WHERE "
                        "json_extract(job_json,'$.agent_task_ref')=? AND json_extract(job_json,'$.agent_run_id')=? "
                        "AND json_extract(job_json,'$.identity')=? AND EXISTS (SELECT 1 FROM json_each(job_json,'$.actor_actions') a "
                        "WHERE json_extract(a.value,'$.action_id')=?) ORDER BY terminal_at DESC LIMIT 1",
                        (task_ref, run_id, identity.get("identity"), action_id)).fetchone()
                except sqlite3.Error:
                    row = None
        if (not row or row[0] != task_ref or row[1] != run_id or row[2] != identity.get("session_id")
                or row[3] != identity.get("group_id") or row[4] != identity.get("bot_qq")
                or row[5] != identity.get("identity")):
            return None
        return self._decode_action_metadata(row[6], row[7], row[8])

    def delivery(self, task_ref: str, stage: str | None, run_id: str | None = None, *,
                 action_id: str | None = None, action_kind: str | None = None,
                 action_status: str | None = None, receipt_id: str | None = None,
                 turn_closed: bool | None = None) -> dict[str, Any]:
        action_values = (action_id, action_kind, action_status, turn_closed)
        has_action = any(value is not None for value in action_values) or receipt_id is not None
        if (not SOURCE_TASK_REF_RE.fullmatch(task_ref or "") or (stage is not None and stage not in SAFE_STAGES)
                or stage is None and not has_action or not isinstance(run_id, str)
                or has_action and (not all(value is not None for value in action_values)
                    or not isinstance(action_id, str) or not ACTION_ID_RE.fullmatch(action_id)
                    or action_kind not in ACTION_KINDS or action_status not in ACTION_STATUSES
                    or action_status == "queued" and action_kind != "start_task"
                    or type(turn_closed) is not bool
                    or receipt_id is not None and (not isinstance(receipt_id, str) or len(receipt_id) > 200
                                                   or re.search(r"[\x00-\x1f]", receipt_id)))):
            return {"status": "refused", "error_code": "delivery_invalid"}
        try:
            if str(uuid.UUID(run_id)) != run_id:
                raise ValueError
        except Exception:
            return {"status": "refused", "error_code": "run_id_invalid"}
        # Verify the source task exists in the original ledger before extending observations.
        try:
            with closing(self._connect()) as db:
                expected_source = "qq_private" if self.surface == "owner" else "qq_group"
                registered = db.execute("SELECT 1 FROM visible_agent_runs WHERE route=? AND source=? AND task_ref=? AND run_id=?",
                                        (self.bound_route, expected_source, task_ref, run_id)).fetchone()
                if not registered:
                    return {"status": "refused", "error_code": "source_run_mismatch"}
                task_action_binding_ok = not task_ref.startswith("task.")
                if task_ref.startswith("task."):
                    result_file=self._deferred_path if self.surface=="group" else self.runtime_root/"qq-worker-state"/"deferred-tasks.sqlite"
                    if not result_file or result_file.is_symlink() or not result_file.is_file():
                        return {"status":"refused","error_code":"task_source_unavailable"}
                    with closing(sqlite3.connect(result_file.as_uri()+"?mode=ro",uri=True)) as tasks:
                        columns={item[1] for item in tasks.execute("PRAGMA table_info(deferred_tasks)").fetchall()}
                        def column(name): return name if name in columns else "NULL AS "+name
                        row=tasks.execute("SELECT "+",".join(column(name) for name in
                            ("session_id","status","receipt_state","task_id","result_id","result_hash","consumption_state","conversation_kind","conversation_id","bot_id"))+
                            " FROM deferred_tasks WHERE task_id=?",(task_ref[5:],)).fetchone()
                    expected_session=(self._group_identity or {}).get("session_id") if self.surface=="group" else self.source_session or OWNER_SESSION
                    identity=self._group_identity or {}
                    private=self._private_identity or {}
                    expected_kind="group" if self.surface=="group" else "private"
                    expected_conversation=identity.get("group_id") if self.surface=="group" else private.get("peer_id")
                    expected_bot=identity.get("bot_qq") if self.surface=="group" else private.get("bot_id")
                    task_state_bound=bool(row and row[0]==expected_session and row[3]==task_ref[5:]
                        and row[4] and isinstance(row[5],str) and re.fullmatch(r"[a-f0-9]{64}",row[5])
                        and row[7]==expected_kind and row[8]==expected_conversation and row[9]==expected_bot
                        and row[1] in {"ready","failed","unknown","delivered","cancelled"}
                        and row[6] in {"delivering","consumed","attention"})
                    action_task_bound=bool(task_state_bound and (row[6]=="delivering"
                        or row[2] in {"SUCCEEDED","UNKNOWN","REJECTED","SILENT"}))
                    task_action_binding_ok = action_task_bound
                    settled_stage={"SUCCEEDED":"send_accepted","UNKNOWN":"send_unknown",
                                   "REJECTED":"send_rejected","SILENT":"silent"}.get(row[2]) if row else None
                    task_final_stage_bound=bool(task_state_bound and row[6] in {"consumed","attention"}
                        and settled_stage==stage)
                    exists=bool(row and row[0]==expected_session and (
                        row[1]=='delivered' and row[2]=='SUCCEEDED' and stage=='send_accepted'
                        or row[1]=='cancelled' and row[2]=='SILENT' and stage=='silent'
                        or row[1]=='unknown' and stage in {'send_unknown','interrupted'}
                        or row[1]=='failed' and stage=='send_rejected'
                        or has_action and (action_task_bound or task_final_stage_bound)))
                    source=expected_source
                elif self.surface == "owner":
                    accepted = db.execute("SELECT 1 FROM accepted_events WHERE key=? AND thread_id=?", (task_ref, self.source_session or OWNER_SESSION)).fetchone()
                    exists = bool(accepted and stage == "send_accepted")
                    if not exists and not accepted:
                        job_path = self.runtime_root / "qq-worker-state" / "events" / f"{task_ref}.json"
                        job = _safe_json_fields(job_path, {"key", "status", "agent_task_ref", "agent_run_id"})
                        stage_matches = bool(job and ((job.get("status") == "unknown" and stage in {"send_unknown", "send_rejected"})
                            or (job.get("status") == "refused" and stage == "interrupted")
                            or (job.get("status") == "silent" and stage == "silent")
                            or (job.get("status") == "accepted" and stage == "send_accepted")))
                        exists = bool(job and job.get("key") == task_ref and job.get("agent_task_ref") == task_ref
                                      and ((job.get("agent_run_id") == run_id and stage_matches)
                                           or (stage == "interrupted" and job.get("status") == "refused")))
                    source = "qq_private"
                else:
                    identity = self._group_identity
                    exists = None
                    if identity:
                        terminal = self.db_path
                        if terminal.is_file() and not terminal.is_symlink():
                            with closing(sqlite3.connect(f"file:{terminal}?mode=ro", uri=True, timeout=3)) as terminal_db:
                                marker = terminal_db.execute("SELECT value FROM terminal_meta WHERE key='identity'").fetchone()
                                if marker and marker[0] == identity["identity"]:
                                    row = terminal_db.execute("SELECT status,json_extract(job_json,'$.agent_task_ref'),json_extract(job_json,'$.agent_run_id'),json_extract(job_json,'$.session_id'),json_extract(job_json,'$.group_id'),json_extract(job_json,'$.bot_qq'),json_extract(job_json,'$.identity') FROM terminal_events WHERE key=?", (task_ref,)).fetchone()
                                    exists = bool(row and row[1] == task_ref and row[2] == run_id
                                                  and row[3] == identity["session_id"] and row[4] == identity["group_id"]
                                                  and row[5] == identity["bot_qq"] and row[6] == identity["identity"]
                                                  and ((row[0] == "accepted" and stage == "send_accepted")
                                                       or (row[0] == "refused" and stage == "send_rejected")
                                                       or (row[0] == "unknown" and stage in {"send_unknown", "interrupted"})
                                                       or (row[0] == "silent" and stage == "silent")))
                        if not exists and stage == "interrupted" and identity:
                            job_path = self.runtime_root / "qq-group-worker-state" / identity["identity"] / f"{task_ref}.json"
                            job = _safe_json_fields(job_path, {"key", "identity", "session_id", "group_id", "bot_qq", "status", "agent_task_ref"})
                            exists = bool(job and job.get("key") == task_ref and job.get("identity") == identity["identity"]
                                and job.get("session_id") == identity["session_id"] and job.get("group_id") == identity["group_id"]
                                and job.get("bot_qq") == identity["bot_qq"] and job.get("agent_task_ref") == task_ref
                                and job.get("status") == "pending")
                    source = "qq_group"
                action_rows = None
                if has_action:
                    if task_ref.startswith("task."):
                        task_action = self._task_result_qq_action(task_ref, action_id)
                        metadata = (turn_closed, [task_action]) if task_action and task_action_binding_ok else None
                        if task_action_binding_ok and ((turn_closed and row[6] == "consumed")
                                or (not turn_closed and row[6] in {"delivering","attention"})):
                            action_rows = metadata[1] if metadata is not None else None
                    else:
                        metadata = self._source_actions(db, task_ref, run_id, action_id)
                        if metadata is not None and metadata[0] == turn_closed:
                            action_rows = metadata[1]
                    observed = next((item for item in action_rows or [] if item["action_id"] == action_id), None)
                    action_matches = bool(observed and observed["kind"] == action_kind
                        and observed["status"] == action_status and observed.get("receipt_id") == receipt_id)
                    if action_kind == "reply":
                        expected_stage = {"accepted":"send_accepted", "unknown":"send_unknown", "refused":"send_rejected"}.get(action_status)
                        action_matches = action_matches and stage == expected_stage
                    elif action_kind == "close":
                        action_matches = action_matches and action_status == "silent" and stage == "silent" and turn_closed is True
                    elif action_kind == "start_task":
                        action_matches = action_matches and stage is None
                    elif action_kind == "memory":
                        action_matches = action_matches and stage is None
                    if action_status == "attempting":
                        action_matches = action_matches and stage is None
                    exists = bool(action_matches and task_action_binding_ok)
                    if not action_matches and task_ref.startswith("task.") and task_final_stage_bound:
                        # The final deferred receipt is authoritative for aggregate outcome,
                        # but it does not prove a specific close/refused action ID.
                        has_action = False
                        exists = True
                if not exists:
                    return {"status": "refused", "error_code": "task_not_found"}
        except Exception:
            return {"status": "refused", "error_code": "source_ledger_unready"}
        # This is observation only; never dispatch or alter source jobs.
        if run_id:
            row = self.get_run(run_id)
            if (row.get("task_ref") != task_ref if has_action else row.get("task_ref") not in {task_ref, None}):
                return {"status": "refused", "error_code": "task_ref_mismatch"}
        if has_action:
            now = _now()
            with closing(self._connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                for action in action_rows:
                    existing = db.execute("SELECT task_ref,source,run_id,kind,status,receipt_id,turn_closed FROM visible_agent_actions WHERE route=? AND action_id=?",
                                          (self.bound_route, action["action_id"])).fetchone()
                    if existing and (existing[0] != task_ref or existing[1] != source or existing[2] != run_id or existing[3] != action["kind"]):
                        db.rollback()
                        return {"status":"refused","error_code":"action_binding_conflict"}
                    if existing:
                        prior_status = existing[4]
                        effective_status = "unknown" if prior_status == "unknown" or action["status"] == "unknown" else (
                            prior_status if prior_status in {"accepted", "refused", "silent"} else action["status"])
                        effective_receipt = existing[5] if prior_status in {"accepted", "unknown", "refused", "silent"} else action["receipt_id"]
                        effective_closed = bool(existing[6]) or turn_closed
                    else:
                        effective_status, effective_receipt, effective_closed = action["status"], action["receipt_id"], turn_closed
                    db.execute("INSERT INTO visible_agent_actions(route,task_ref,source,run_id,action_id,kind,status,receipt_id,turn_closed,updated_at) "
                               "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(route,action_id) DO UPDATE SET status=excluded.status,receipt_id=excluded.receipt_id,turn_closed=excluded.turn_closed,updated_at=excluded.updated_at",
                               (self.bound_route, task_ref, source, run_id, action["action_id"], action["kind"], effective_status,
                                effective_receipt, int(effective_closed), now))
                observed_rows = db.execute("SELECT kind,status FROM visible_agent_actions WHERE route=? AND task_ref=? AND run_id=?",
                                           (self.bound_route, task_ref, run_id)).fetchall()
                has_reply = any(item[0] == "reply" for item in observed_rows)
                aggregate = ("send_unknown" if any(kind == "reply" and status == "unknown" for kind, status in observed_rows) else
                    "send_accepted" if any(kind == "reply" and status == "accepted" for kind, status in observed_rows) else
                    "send_rejected" if any(kind == "reply" and status == "refused" for kind, status in observed_rows) else
                    "silent" if turn_closed and any(item[0] == "close" and item[1] == "silent" for item in observed_rows) else None)
                if aggregate is not None:
                    db.execute("INSERT INTO visible_agent_delivery(route,task_ref,source,stage,run_id,updated_at) VALUES(?,?,?,?,?,?) "
                               "ON CONFLICT(route,task_ref) DO UPDATE SET source=excluded.source,stage=excluded.stage,run_id=excluded.run_id,updated_at=excluded.updated_at",
                               (self.bound_route, task_ref, source, aggregate, run_id, now))
                elif stage is not None:
                    aggregate = stage
                if aggregate is not None:
                    terminal_status = "completed" if has_reply else "silent"
                    db.execute("UPDATE visible_agent_runs SET delivery_status=?,status=CASE "
                               "WHEN status IN ('queued','running') AND ?=1 THEN ? "
                               "WHEN status='silent' AND ?=1 AND ?=1 THEN 'completed' ELSE status END,updated_at=? "
                               "WHERE route=? AND source=? AND task_ref=? AND run_id=?",
                               (aggregate, int(turn_closed), terminal_status, int(turn_closed), int(has_reply), now,
                                self.bound_route, source, task_ref, run_id))
                db.commit()
            return {"status":"observed","task_ref":task_ref,"stage":aggregate,"run_id":run_id,
                    "delivery_status":aggregate,"action_id":action_id,"action_status":action_status,"turn_closed":turn_closed}
        with closing(self._connect()) as db:
            db.execute("INSERT INTO visible_agent_delivery(route,task_ref,source,stage,run_id,updated_at) VALUES(?,?,?,?,?,?) ON CONFLICT(route,task_ref) DO UPDATE SET source=excluded.source,stage=excluded.stage,run_id=COALESCE(excluded.run_id,visible_agent_delivery.run_id),updated_at=excluded.updated_at",
                       (self.bound_route, task_ref, source, stage, run_id, _now()))
            execution_status = "interrupted" if stage == "interrupted" else "silent" if stage == "silent" else "completed"
            db.execute("UPDATE visible_agent_runs SET delivery_status=?,status=CASE WHEN status IN ('queued','running') THEN ? ELSE status END,updated_at=? WHERE route=? AND source=? AND task_ref=? AND run_id=?",
                       (stage, execution_status, _now(), self.bound_route, source, task_ref, run_id))
        return {"status": "observed", "task_ref": task_ref, "stage": stage, "run_id": run_id, "delivery_status": stage}


def begin_source_run(runtime_root: Path, session_id: str, task_ref: str,
                     group_id: str | None = None, bot_id: str | None = None,
                     *, native_visible: bool = False, shared_thread_id: str | None = None,
                     execution_lifecycle: str = "shared") -> tuple[AgentRuntime, str]:
    if type(native_visible) is not bool or execution_lifecycle not in {"shared", "episode", "session24h"}:
        raise model.SafeFailure("input_invalid")
    profile_root = DEFAULT_PROFILE_ROOT.resolve(strict=True)
    supplied_root = Path(runtime_root).absolute()
    resolved = supplied_root.resolve(strict=True)
    if supplied_root != resolved or not resolved.is_dir():
        raise model.SafeFailure("foreign_session")
    if group_id is None:
        runtime = _admitted_private_runtime(resolved, session_id)
    elif _is_within(resolved, profile_root):
        # Production routes are authoritative here; any mismatch fails closed and never
        # falls through to fixture discovery.
        manifest_path = profile_root / "companion-routes.json"
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise model.SafeFailure("foreign_session")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        matches = _matching_route_entries(manifest, resolved, session_id)
        if len(matches) != 1 or not bot_id:
            raise model.SafeFailure("foreign_session")
        runtime = AgentRuntime(PROJECT_ROOT, profile_root, "group", matches[0]["key"])
        identity = runtime._group_identity or {}
        if identity.get("group_id") != str(group_id) or identity.get("bot_qq") != str(bot_id):
            raise model.SafeFailure("foreign_session")
    else:
        runtime = _fixture_group_runtime(resolved, session_id, str(group_id), str(bot_id or ""))
    # A global mode switch applies to new sources. Existing sources retain their
    # exact stored mode and still pass all original recovery/no-send checks.
    if native_visible and shared_thread_id == "auto":
        execution_lifecycle = runtime.source_execution_lifecycle(task_ref, execution_lifecycle)
    return runtime, runtime.register_source_run(task_ref, native_visible=native_visible,
        shared_thread_id=shared_thread_id, execution_lifecycle=execution_lifecycle)


def _admitted_private_runtime(root: Path, session_id: str, *, read_only: bool = False) -> AgentRuntime:
    """Validate the supplied conversation binding, not who may enter the bridge."""
    if not (root.is_relative_to(DEFAULT_PROFILE_ROOT) or (root/FIXTURE_MARKER).is_file()):
        raise model.SafeFailure("foreign_session")
    model._validate_identity_config(model._read_config(root),session_id)
    ledger=root/"qq-worker-state"/"accepted-ledger.sqlite"
    if ledger.is_symlink() or not ledger.is_file():
        raise model.SafeFailure("foreign_session")
    with closing(sqlite3.connect(ledger.as_uri()+"?mode=ro",uri=True)) as db:
        row=db.execute("SELECT value FROM ledger_meta WHERE key='thread_id'").fetchone()
        if not row or row[0]!=session_id:
            raise model.SafeFailure("foreign_session")
    return AgentRuntime(PROJECT_ROOT,root,"owner",source_session=session_id,read_only=read_only)


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _matching_route_entries(manifest: dict[str, Any], runtime_root: Path, session_id: str) -> list[dict[str, Any]]:
    if manifest.get("schema") != "companion-routes-v1" or type(manifest.get("groups")) is not list:
        return []
    result = []
    for entry in manifest["groups"]:
        if type(entry) is not dict or not isinstance(entry.get("key"), str) or not isinstance(entry.get("runtime_root"), str):
            continue
        root_value = Path(entry["runtime_root"])
        if not root_value.is_absolute() or entry.get("session_id") != session_id:
            continue
        try:
            if root_value.absolute() == runtime_root:
                result.append(entry)
        except Exception:
            continue
    return result


def _fixture_group_runtime(runtime_root: Path, session_id: str, group_id: str | None = None,
                           bot_id: str | None = None) -> AgentRuntime:
    fixture_output = VISIBLE_FIXTURE_OUTPUT_ROOT.resolve(strict=True)
    if not _is_within(runtime_root, fixture_output):
        raise model.SafeFailure("foreign_session")
    candidates: list[Path] = []
    current = runtime_root
    for _ in range(8):
        if not _is_within(current, fixture_output):
            break
        marker = current / FIXTURE_MARKER
        routes = current / "companion-routes.json"
        if (marker.is_file() and not marker.is_symlink()
                and routes.is_file() and not routes.is_symlink()):
            candidates.append(current)
        if current == fixture_output:
            break
        current = current.parent
    if len(candidates) != 1:
        raise model.SafeFailure("foreign_session")
    fixture_profile = candidates[0]
    manifest = json.loads((fixture_profile / "companion-routes.json").read_text(encoding="utf-8"))
    matches = _matching_route_entries(manifest, runtime_root, session_id)
    if len(matches) != 1 or matches[0].get("enabled") is not True or matches[0].get("paused") is not False:
        raise model.SafeFailure("foreign_session")
    try:
        runtime = AgentRuntime(PROJECT_ROOT, fixture_profile, "group", matches[0]["key"])
    except Exception as exc:
        raise model.SafeFailure("foreign_session") from exc
    identity = runtime._group_identity or {}
    if (identity.get("session_id") != session_id
            or (group_id is not None and identity.get("group_id") != str(group_id))
            or (bot_id is not None and identity.get("bot_qq") != str(bot_id))):
        raise model.SafeFailure("foreign_session")
    return runtime


def _resolve_cli_runtime(runtime_root: Path, session_id: str) -> AgentRuntime:
    """Resolve a CLI scope only through the fixed production profile or marked fixtures."""
    supplied = Path(runtime_root).absolute()
    selected = supplied.resolve(strict=True)
    if supplied != selected or not selected.is_dir():
        raise model.SafeFailure("foreign_session")
    profile_root = DEFAULT_PROFILE_ROOT.resolve(strict=True)
    if (selected/"model-private.json").is_file():
        return _admitted_private_runtime(selected,session_id)
    if selected == profile_root:
        if session_id != OWNER_SESSION:
            raise model.SafeFailure("foreign_session")
        return AgentRuntime(PROJECT_ROOT, profile_root, "owner")
    if _is_within(selected, profile_root):
        # Production scope is authoritative. Never fall through to fixture discovery.
        manifest_path = profile_root / "companion-routes.json"
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise model.SafeFailure("foreign_session")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        matches = _matching_route_entries(manifest, selected, session_id)
        group_routes = profile_root / "group-routes"
        if (len(matches) != 1 or selected.parent.resolve(strict=True) != group_routes.resolve(strict=True)
                or matches[0].get("enabled") is not True or matches[0].get("paused") is not False):
            raise model.SafeFailure("foreign_session")
        return AgentRuntime(PROJECT_ROOT, profile_root, "group", matches[0]["key"])
    return _fixture_group_runtime(selected, session_id)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--session-id", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    delivery = sub.add_parser("delivery")
    delivery.add_argument("--task-ref", required=True)
    delivery.add_argument("--stage", choices=sorted(SAFE_STAGES))
    delivery.add_argument("--run-id")
    delivery.add_argument("--action-id")
    delivery.add_argument("--action-kind", choices=sorted(ACTION_KINDS))
    delivery.add_argument("--action-status", choices=sorted(ACTION_STATUSES))
    delivery.add_argument("--receipt-id")
    delivery.add_argument("--turn-closed", choices=("true", "false"))
    archive = sub.add_parser("archive")
    archive.add_argument("--run-id", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        runtime = _resolve_cli_runtime(args.runtime_root, args.session_id)
        if args.command == "archive":
            result = runtime.archive_source_episode(args.run_id)
        else:
            result = runtime.delivery(args.task_ref, args.stage, args.run_id,
                action_id=args.action_id, action_kind=args.action_kind, action_status=args.action_status,
                receipt_id=args.receipt_id, turn_closed=(args.turn_closed == "true") if args.turn_closed is not None else None)
    except Exception:
        result = {"status": "refused", "error_code": "runtime_unavailable"}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result.get("status") in {"observed", "archived", "archive_pending", "retained"} else 2


if __name__ == "__main__":
    raise SystemExit(main())

