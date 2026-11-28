"""Narrow Python bridge from the GPT娘 plugin to existing companion tools.

The bridge binds all paths and session identity at construction. Tool arguments
can select only documented actions and (on owner surface) exact manifest route
keys; they can never supply filesystem roots, session IDs, commands, or process
arguments.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat as stat_module
import subprocess
import sys
from typing import Any, Callable
from urllib.parse import quote

PROJECT_ROOT = Path(r"C:\dev\Nai").resolve()
PROFILE_ROOT = PROJECT_ROOT / "outputs" / "2026-10-27-gpt-companion-roadmap" / "runtime-data"
OWNER_SESSION = "d3d12778-982b-54a0-87e8-42c0ee60fdd8"
PERSONA_RELATIVE = Path("outputs/2026-10-27-gpt-companion-roadmap/runtime-data/persona/wakaba_mutsumi.md")
CONTEXT_PROVIDER = PROJECT_ROOT / "outputs" / "2026-10-27-gpt-companion-roadmap" / "recovery-integration" / "memory-bridge" / "companion_context_mcp.py"
MANAGER = PROJECT_ROOT / "tools" / "companion-runtime" / "companion_manage.mjs"
GROUP_CONTEXT_HELPER = Path(__file__).resolve().with_name("bridge_node.mjs")
ROUTE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_ARGUMENT_BYTES = 64 * 1024
MAX_JSON_BYTES = 256 * 1024
MAX_QUERY = 512
MAX_MESSAGES = 6
MAX_GROUP_CONTEXT_CHARS = 12_000
MAX_TASKS = 20
AGENT_TOOL_NAMES = ("gptniang_agent_open", "gptniang_agent_start", "gptniang_agent_list",
                    "gptniang_agent_get", "gptniang_agent_cancel")

TOOL_NAMES = (
    "gptniang_status", "gptniang_control", "gptniang_persona",
    "gptniang_owner_context", "gptniang_group_context", "gptniang_task_status",
)
OWNER_TOOLS = TOOL_NAMES + AGENT_TOOL_NAMES
GROUP_TOOL_NAMES = (
    "gptniang_status", "gptniang_persona", "gptniang_group_context", "gptniang_task_status",
)


def _string_schema(maximum: int, *, minimum: int = 1) -> dict[str, Any]:
    return {"type": "string", "minLength": minimum, "maxLength": maximum}


def _object_schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def _tool(name: str, description: str, schema: dict[str, Any], *, readonly: bool = True) -> dict[str, Any]:
    return {"name": name, "description": description, "inputSchema": schema,
            "annotations": {"readOnlyHint": readonly, "openWorldHint": False}}


def _schemas(surface: str) -> list[dict[str, Any]]:
    route = _string_schema(64)
    messages = {"type": "array", "maxItems": MAX_MESSAGES, "items": _object_schema({
        "role": {"type": "string", "enum": ["user", "assistant"]},
        "content": _string_schema(6000), "speaker": _string_schema(80),
    }, ["role", "content"])}
    definitions = {
        "gptniang_status": _tool("gptniang_status", "读取固定私聊或精确群路由的安全状态摘要。",
            _object_schema({"target": {"type": "string", "enum": ["group"] if surface == "group" else ["all", "private", "group"]},
                            "route": route}, ["target"])),
        "gptniang_control": _tool("gptniang_control", "按精确目标执行允许的启动、停止或群暂停操作。",
            _object_schema({"target": {"type": "string", "enum": ["private", "group"]},
                            "route": route,
                            "action": {"type": "string", "enum": ["start", "stop", "pause"]}}, ["target", "action"]), readonly=False),
        "gptniang_persona": _tool("gptniang_persona", "查看同一 canonical 共享人格卡的来源，或按需读取公开原件。",
            _object_schema({"include_text": {"type": "boolean"}}, [])),
        "gptniang_owner_context": _tool("gptniang_owner_context", "按 query 通过既有只读 context/recall 读取固定 master profile。",
            _object_schema({"query": _string_schema(MAX_QUERY)}, ["query"])),
        "gptniang_group_context": _tool("gptniang_group_context", "按固定群路由使用同一有界上下文 helper 整理显式提供的群消息。",
            _object_schema({"route": route, "query": _string_schema(MAX_QUERY), "messages": messages}, ["route", "query"])),
        "gptniang_task_status": _tool("gptniang_task_status", "只读查询固定群路由的安全任务状态元数据。",
            _object_schema({"route": route, "task_id": _string_schema(200)}, ["route"])),
        "gptniang_agent_open": _tool("gptniang_agent_open", "打开本机 GPT娘 agent 执行面板；不会创建新Codex聊天或发送 QQ。仅运行记录明确标注native_visible并含有效thread ID时，面板才显示对应既有agent聊天入口。",
            _object_schema({}, []), readonly=False),
        "gptniang_agent_start": _tool("gptniang_agent_start", "启动本地有界 agent 任务，仅生成本地结果，不发送 QQ。",
            _object_schema({"prompt": _string_schema(6000), "request_id": _string_schema(120), "route": route}, ["prompt", "request_id"]), readonly=False),
        "gptniang_agent_list": _tool("gptniang_agent_list", "查看本地 agent 与原账本任务的安全投影。",
            _object_schema({"route": route, "limit": {"type": "integer", "minimum": 1, "maximum": 50}}, [])),
        "gptniang_agent_get": _tool("gptniang_agent_get", "读取一个本地 agent 任务的进展与最终结果。",
            _object_schema({"run_id": _string_schema(128), "route": route}, ["run_id"])),
        "gptniang_agent_cancel": _tool("gptniang_agent_cancel", "取消由插件启动的本地 agent 任务。",
            _object_schema({"run_id": _string_schema(128), "route": route}, ["run_id"]), readonly=False),
    }
    names = GROUP_TOOL_NAMES if surface == "group" else OWNER_TOOLS
    return [definitions[name] for name in names]


def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _matches(value: Any, schema: dict[str, Any]) -> bool:
    kind = schema.get("type")
    if kind == "object":
        if type(value) is not dict:
            return False
        props = schema.get("properties", {})
        return (not (schema.get("additionalProperties") is False and set(value) - set(props))
                and set(schema.get("required", [])) <= set(value)
                and all(key not in props or _matches(item, props[key]) for key, item in value.items()))
    if kind == "array":
        return (type(value) is list and len(value) <= schema.get("maxItems", 1_000_000)
                and all(_matches(item, schema.get("items", {})) for item in value))
    if kind == "string":
        return (type(value) is str and len(value) >= schema.get("minLength", 0)
                and len(value) <= schema.get("maxLength", 1_000_000)
                and ("enum" not in schema or value in schema["enum"]))
    if kind == "integer":
        return (type(value) is int
                and value >= schema.get("minimum", -1_000_000_000)
                and value <= schema.get("maximum", 1_000_000_000))
    if kind == "boolean":
        return type(value) is bool
    return False


def _safe_file(path: Path, *, maximum: int = MAX_JSON_BYTES) -> bytes:
    try:
        stat = path.lstat()
        if not path.is_file() or path.is_symlink() or stat.st_size > maximum:
            raise ValueError("unsafe_file")
        resolved = path.resolve(strict=True)
        if resolved != path.absolute():
            raise ValueError("unsafe_path")
        return path.read_bytes()
    except Exception as exc:
        raise ValueError("file_unavailable") from exc


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(_safe_file(path).decode("utf-8"))
        if type(value) is not dict:
            raise ValueError("invalid_shape")
        return value
    except Exception as exc:
        raise ValueError("config_unavailable") from exc


def _within(root: Path, target: Path) -> bool:
    try:
        target.relative_to(root)
        return target != root
    except ValueError:
        return False


class CompanionBridge:
    """Instance-bound gateway exposed to the MCP server."""

    def __init__(self, project_root: str | os.PathLike[str], profile_root: str | os.PathLike[str],
                 surface: str = "owner", bound_route: str | None = None,
                 invoker: Callable[[str, dict[str, Any]], Any] | None = None):
        self.invoker = invoker
        self.surface = surface
        if surface not in ("owner", "group"):
            raise ValueError("surface_invalid")
        self.project_root = self._bind_directory(project_root, "project_root")
        self.profile_root = self._bind_directory(profile_root, "profile_root")
        if surface == "group":
            if not isinstance(bound_route, str) or not ROUTE_RE.fullmatch(bound_route):
                raise ValueError("route_invalid")
            self.bound_route = bound_route
        else:
            if bound_route is not None:
                raise ValueError("owner_route_invalid")
            self.bound_route = None
        self._test_bound = invoker is not None
        if not self._test_bound and (self.project_root != PROJECT_ROOT or self.profile_root != PROFILE_ROOT):
            raise ValueError("runtime_binding_mismatch")
        if self._test_bound and self.project_root != PROJECT_ROOT:
            if not (self.project_root / ".gptniang-test-project").is_file():
                raise ValueError("test_project_marker_required")
        if self._test_bound and self.profile_root != PROFILE_ROOT:
            if not _within(self.project_root, self.profile_root) or not (self.profile_root / ".gptniang-test-profile").is_file():
                raise ValueError("test_profile_marker_required")

    @staticmethod
    def _bind_directory(value: str | os.PathLike[str], code: str) -> Path:
        try:
            path = Path(value).absolute()
            file_stat = path.lstat()
            resolved = path.resolve(strict=True)
            if not stat_module.S_ISDIR(file_stat.st_mode) or stat_module.S_ISLNK(file_stat.st_mode) or resolved != path:
                raise ValueError(code)
            return resolved
        except Exception as exc:
            raise ValueError(code) from exc

    def tool_specs(self) -> list[dict[str, Any]]:
        return _schemas(self.surface)

    def _refused(self, reason: str) -> dict[str, Any]:
        return {"status": "refused", "reason": reason}

    def _unavailable(self, reason: str) -> dict[str, Any]:
        return {"status": "unavailable", "reason": reason}

    def _route_arg(self, args: dict[str, Any]) -> str | None:
        value = args.get("route")
        if self.surface == "group":
            if value is not None and value != self.bound_route:
                return None
            return self.bound_route
        if not isinstance(value, str) or not ROUTE_RE.fullmatch(value):
            return None
        return value

    def call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        allowed = GROUP_TOOL_NAMES if self.surface == "group" else OWNER_TOOLS
        if name not in allowed:
            return self._refused("tool_not_available")
        if type(args) is not dict or _json_size(args) > MAX_ARGUMENT_BYTES:
            return self._refused("arguments_invalid")
        specs = {item["name"]: item for item in self.tool_specs()}
        if not _matches(args, specs[name]["inputSchema"]):
            return self._refused("arguments_invalid")

        if name == "gptniang_status":
            return self._status(args)
        if name == "gptniang_control":
            return self._control(args)
        if name == "gptniang_persona":
            return self._persona(args.get("include_text", False))
        if name == "gptniang_owner_context":
            if self.surface != "owner":
                return self._refused("owner_surface_required")
            return self._owner_context(args["query"])
        if name == "gptniang_group_context":
            return self._group_context(args)
        if name == "gptniang_task_status":
            return self._task_status(args)
        if name in AGENT_TOOL_NAMES:
            if self.surface != "owner":
                return self._refused("owner_surface_required")
            return self._agent_call(name, args)
        return self._refused("tool_not_available")

    def _agent_call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        route = args.get("route")
        if route is not None:
            try:
                self._resolve_route(route, require_active=True)
            except Exception:
                return self._refused("route_scope_unavailable")
        if name == "gptniang_agent_start" and not re.fullmatch(r"[A-Za-z0-9._:-]{1,120}", args.get("request_id", "")):
            return self._refused("request_id_invalid")
        try:
            from visible_panel import agent_tool_call
            return agent_tool_call(name, args, project_root=self.project_root,
                                   profile_root=self.profile_root, route=route)
        except Exception:
            return self._unavailable("agent_panel_unavailable")

    def _status(self, args: dict[str, Any]) -> dict[str, Any]:
        target = args["target"]
        if self.surface == "group" and target != "group":
            return self._refused("group_scope_only")
        if target == "private":
            if self.surface != "owner":
                return self._refused("owner_surface_required")
            return self._manager({"target": "private", "command": "status"})
        if target == "all":
            if self.surface != "owner" or "route" in args:
                return self._refused("owner_surface_required")
            return self._manager({"target": "all", "command": "status"})
        route = self._route_arg(args)
        if route is None:
            return self._refused("route_scope_mismatch" if self.surface == "group" else "route_required")
        return self._manager({"target": "group", "command": "group-status", "route": route})

    def _control(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.surface != "owner":
            return self._refused("owner_surface_required")
        target, action = args["target"], args["action"]
        if target == "private":
            if action not in ("start", "stop") or "route" in args:
                return self._refused("control_not_allowed")
            return self._manager({"target": "private", "command": action})
        route = self._route_arg(args)
        if route is None:
            return self._refused("route_required")
        if action not in ("start", "stop", "pause"):
            return self._refused("control_not_allowed")
        return self._manager({"target": "group", "command": f"group-{action}", "route": route})

    def _persona(self, include_text: bool) -> dict[str, Any]:
        path = self.project_root / PERSONA_RELATIVE
        try:
            raw = _safe_file(path, maximum=128 * 1024)
            result: dict[str, Any] = {"status": "ok", "source": PERSONA_RELATIVE.as_posix(),
                                      "same_canonical_source": True, "included": include_text,
                                      "sha256": hashlib.sha256(raw).hexdigest()}
            if include_text:
                result["text"] = raw.decode("utf-8")
            return result
        except Exception:
            return self._unavailable("persona_unavailable")

    def _owner_context(self, query: str) -> dict[str, Any]:
        if self.surface != "owner":
            return self._refused("owner_surface_required")
        return self._invoke("owner_context", {"profile_root": str(self.profile_root),
                                                "session_id": OWNER_SESSION, "query": query})

    def _group_context(self, args: dict[str, Any]) -> dict[str, Any]:
        route = self._route_arg(args)
        if route is None:
            return self._refused("route_scope_mismatch" if self.surface == "group" else "route_required")
        try:
            binding = self._resolve_route(route, require_active=True)
        except ValueError:
            return self._unavailable("group_route_unavailable")
        payload = {"route": route, "query": args["query"], "messages": args.get("messages", []),
                   "session_id": binding["session_id"], "runtime_root": str(binding["runtime_root"])}
        return self._invoke("group_context", payload)

    def _task_status(self, args: dict[str, Any]) -> dict[str, Any]:
        route = self._route_arg(args)
        if route is None:
            return self._refused("route_scope_mismatch" if self.surface == "group" else "route_required")
        try:
            binding = self._resolve_route(route, require_active=False)
            config = self._group_config(binding)
            state_dir = binding["runtime_root"] / "qq-group-worker-state"
            try:
                state_stat = state_dir.lstat()
            except FileNotFoundError:
                return {"status": "empty", "tasks": []}
            if stat_module.S_ISLNK(state_stat.st_mode) or not stat_module.S_ISDIR(state_stat.st_mode) or state_dir.resolve(strict=True) != state_dir:
                return self._unavailable("task_store_unavailable")
            database = state_dir / f"deferred-{config['identity']}.sqlite"
            try:
                file_stat = database.lstat()
            except FileNotFoundError:
                return {"status": "empty", "tasks": []}
            if stat_module.S_ISLNK(file_stat.st_mode) or not database.is_file() or file_stat.st_size > 128 * 1024 * 1024:
                return self._unavailable("task_store_unavailable")
            uri = database.as_uri() + "?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=1.0)
            try:
                connection.row_factory = sqlite3.Row
                columns = {row[1] for row in connection.execute("PRAGMA table_info(deferred_tasks)")}
                required = {"task_id", "status", "created_at", "updated_at", "unknown_reason", "session_id", "group_id", "bot_id"}
                if not required <= columns:
                    return self._unavailable("task_store_schema_invalid")
                task_id = args.get("task_id")
                where = "session_id=? AND group_id=? AND bot_id=?"
                parameters: list[Any] = [config["session_id"], config["group_id"], config["bot_id"]]
                if task_id is not None:
                    where += " AND task_id=?"
                    parameters.append(task_id)
                rows = connection.execute(
                    f"SELECT task_id,status,created_at,updated_at,unknown_reason FROM deferred_tasks WHERE {where} ORDER BY created_at DESC LIMIT ?",
                    (*parameters, 1 if task_id is not None else MAX_TASKS)).fetchall()
                allowed_status = {"pending", "claimed", "ready", "delivering", "delivered", "unknown", "failed", "cancelled"}
                tasks = []
                for row in rows:
                    status = row["status"] if row["status"] in allowed_status else "unknown"
                    reason = row["unknown_reason"]
                    if not isinstance(reason, str) or not re.fullmatch(r"[a-z0-9_]{1,80}", reason):
                        reason = None
                    tasks.append({"task_id": row["task_id"], "status": status,
                        "created_at": row["created_at"], "updated_at": row["updated_at"],
                        "unknown_reason": reason})
                return {"status": "ok", "tasks": tasks}
            finally:
                connection.close()
        except Exception:
            return self._unavailable("task_store_unavailable")

    def _resolve_route(self, route: str, *, require_active: bool) -> dict[str, Any]:
        if not ROUTE_RE.fullmatch(route):
            raise ValueError("route_invalid")
        manifest = _read_json(self.profile_root / "companion-routes.json")
        if manifest.get("schema") != "companion-routes-v1" or type(manifest.get("groups")) is not list:
            raise ValueError("manifest_invalid")
        seen: set[str] = set()
        selected = None
        for entry in manifest["groups"]:
            if type(entry) is not dict or not isinstance(entry.get("key"), str) or not ROUTE_RE.fullmatch(entry["key"]):
                raise ValueError("manifest_invalid")
            if entry["key"] in seen:
                raise ValueError("manifest_invalid")
            seen.add(entry["key"])
            if entry["key"] == route:
                selected = entry
        if selected is None:
            raise ValueError("route_missing")
        if (type(selected.get("runtime_root")) is not str or not Path(selected["runtime_root"]).is_absolute()
                or type(selected.get("session_id")) is not str or not selected["session_id"]
                or type(selected.get("enabled")) is not bool or type(selected.get("paused")) is not bool):
            raise ValueError("route_invalid")
        raw_root = Path(selected["runtime_root"]).absolute()
        root = raw_root.resolve(strict=True)
        if raw_root != root or not root.is_dir() or not _within(self.project_root, root):
            raise ValueError("route_root_invalid")
        if require_active and (selected["enabled"] is not True or selected["paused"] is not False):
            raise ValueError("route_inactive")
        binding = {"route": route, "runtime_root": root, "session_id": selected["session_id"],
                   "enabled": selected["enabled"], "paused": selected["paused"]}
        config = self._group_config(binding)
        if require_active and not config["active"]:
            raise ValueError("group_disabled")
        return {**binding, "config": config}

    def _group_config(self, binding: dict[str, Any]) -> dict[str, Any]:
        root, session_id = binding["runtime_root"], binding["session_id"]
        worker = _read_json(root / "worker-group.json")
        route = _read_json(root / "qq-group.json")
        model = _read_json(root / "model-group.json")
        group_id = str(worker.get("group_id", ""))
        bot_id = str(route.get("bot_qq", ""))
        if (worker.get("session_id") != session_id or route.get("session_id") != session_id
                or model.get("session_id") != session_id or not re.fullmatch(r"[1-9]\d*", group_id)
                or not re.fullmatch(r"[1-9]\d*", bot_id) or not group_id.isascii() or not bot_id.isascii()
                or route.get("group_id") != group_id or route.get("account_id") != bot_id
                or model.get("group_id") != group_id or model.get("bot_id") != bot_id
                or model.get("persona_path") != str((self.project_root / PERSONA_RELATIVE))):
            raise ValueError("group_scope_mismatch")
        snapshot = {"sessionId": session_id, "groupId": group_id, "botId": bot_id, "accountId": bot_id}
        identity = hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
        active = (binding["enabled"] is True and binding["paused"] is False
                  and worker.get("enabled") is True and worker.get("paused") is False
                  and route.get("enabled") is True and route.get("paused") is False
                  and model.get("enabled") is True and model.get("paused") is False)
        return {"session_id": session_id, "group_id": group_id, "bot_id": bot_id,
                "identity": identity, "active": active}

    def _manager(self, request: dict[str, Any]) -> dict[str, Any]:
        if self.invoker is not None:
            return self._invoke("manager", request)
        if request["target"] == "private":
            command = request["command"]
            args = [str(MANAGER), command, "--root", str(self.profile_root), "--session-id", OWNER_SESSION]
            return self._run_json_command(args, self.project_root)
        if request["target"] == "group":
            args = [str(MANAGER), request["command"], "--route", request["route"]]
            return self._run_json_command(args, self.project_root)
        private = self._run_json_command([str(MANAGER), "status", "--root", str(self.profile_root),
                                         "--session-id", OWNER_SESSION], self.project_root)
        groups = self._run_json_command([str(MANAGER), "groups", "--routes-root", str(self.profile_root)], self.project_root)
        return {"status": "ok", "private": private, "groups": groups}

    def _invoke(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            if self.invoker is not None:
                result = self.invoker(operation, payload)
            elif operation == "group_context":
                result = self._run_group_context(payload)
            elif operation == "owner_context":
                result = self._owner_context_default(payload["query"])
            else:
                return self._unavailable("bridge_operation_unavailable")
            if type(result) is dict and _json_size(result) <= MAX_JSON_BYTES:
                return result
            return self._unavailable("bridge_result_invalid")
        except Exception:
            return self._unavailable(f"{operation}_unavailable")

    def _run_group_context(self, payload: dict[str, Any]) -> dict[str, Any]:
        messages = payload.get("messages", [])
        helper_payload = {"operation": "group_context", "project_root": str(self.project_root),
                          "route": payload["route"], "query": payload["query"], "messages": messages}
        return self._run_json_command([str(GROUP_CONTEXT_HELPER)], self.project_root, helper_payload)

    def _run_json_command(self, argv: list[str], cwd: Path, input_json: dict[str, Any] | None = None,
                          *, refusal_command: str | None = None, environment: dict[str, str] | None = None) -> dict[str, Any]:
        executable = shutil.which("node")
        if not executable:
            return self._unavailable("node_unavailable")
        if len(argv) == 1 and argv[0] == str(GROUP_CONTEXT_HELPER):
            args = [executable, *argv]
            request = input_json
        else:
            args = [executable, *argv]
            request = None
        try:
            completed = subprocess.run(args, cwd=str(cwd), input=None if request is None else json.dumps(request, ensure_ascii=False),
                                       text=True, encoding="utf-8", errors="strict", capture_output=True,
                                       timeout=15, shell=False, check=False,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                       **({"env":{**os.environ,**environment}} if environment else {}))
            raw = completed.stdout
            if not raw or len(raw.encode("utf-8")) > MAX_JSON_BYTES:
                return self._unavailable("command_failed")
            value = json.loads(raw)
            if type(value) is not dict:
                return self._unavailable("command_output_invalid")
            if completed.returncode != 0 and not (completed.returncode == 2 and refusal_command
                    and value.get("command") == refusal_command and value.get("status") == "refused"):
                return self._unavailable("command_failed")
            return value
        except Exception:
            return self._unavailable("command_failed")

    def _owner_context_default(self, query: str) -> dict[str, Any]:
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "read_companion_context", "arguments": {"query": query}}}
        try:
            completed = subprocess.run([sys.executable, str(CONTEXT_PROVIDER)], cwd=str(self.project_root),
                input=json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n", text=True,
                encoding="utf-8", errors="strict", capture_output=True, timeout=20, shell=False, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if completed.returncode != 0 or len(completed.stdout.encode("utf-8")) > 16_384:
                return self._unavailable("owner_context_unavailable")
            line = next((item for item in completed.stdout.splitlines() if item.strip()), "")
            response = json.loads(line)
            result = response.get("result")
            blocks = result.get("content") if type(result) is dict else None
            if type(blocks) is not list or not blocks or type(blocks[0]) is not dict:
                return self._unavailable("owner_context_unavailable")
            payload = json.loads(blocks[0].get("text", ""))
            if result.get("isError") is True or type(payload) is not dict:
                return self._unavailable("owner_context_unavailable")
            try:
                experiences = self._owner_experiences(query,include_index=True)
                if experiences["experiences"]:
                    payload["experiences"] = experiences["experiences"]
                if experiences["index"]["current"]:
                    payload["experience_index"] = experiences["index"]
            except (OSError, ValueError, sqlite3.Error, RuntimeError, subprocess.SubprocessError):
                payload["experience_recall"] = {"status": "unavailable"}
            return payload
        except Exception:
            return self._unavailable("owner_context_unavailable")

    def _owner_experiences(self, query: str, *, include_index: bool = False):
        empty = {"experiences":[],"index":{"status":"empty","current":0,"indexed":0}} if include_index else []
        from desktop_hook import TARGET_SESSION_ID

        route = _read_json(self.profile_root / "qq-private.json")
        if route.get("thread_id") != OWNER_SESSION:
            return empty
        source = self.project_root / "tools" / "companion-runtime" / "companion_learning.py"
        spec = importlib.util.spec_from_file_location("_nai_owner_learning", source)
        if spec is None or spec.loader is None:
            return empty
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        common = {"personaId": "wakaba_mutsumi", "sessionId": OWNER_SESSION}
        scopes = [
            {**common, "kind": "private", "conversationId": route.get("master_qq"), "botId": route.get("bot_qq")},
            {**common, "kind": "desktop", "conversationId": TARGET_SESSION_ID, "botId": "nai"},
        ]
        if (not getattr(self, "allow_semantic_experience_recall", True)
                or os.environ.get("COMPANION_EXPERIENCE_SEMANTIC_RECALL") != "1"):
            return module.read_authorized_experiences(self.profile_root, scopes, query,include_index=include_index)

        def request(operation, material):
            response = subprocess.run([sys.executable, "-X", "utf8", str(source.with_name("companion_experience_classifier.py")), operation],
                input=json.dumps(material, ensure_ascii=False),
                text=True, encoding="utf-8", capture_output=True, timeout=35, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if response.returncode != 0 or len(response.stdout) > 16_384:
                raise RuntimeError("semantic_recall_unavailable")
            return json.loads(response.stdout)

        def rank(request_query, pool):
            bounded_pool = [{key: row[key] for key in ("candidate_id", "subject", "summary")} for row in pool]
            return request("--recall", {"query": request_query, "pool": bounded_pool})

        return module.read_authorized_experiences(self.profile_root, scopes, query, semantic_rank=rank,
                                                  semantic_expand=lambda text: request("--expand-recall", text),include_index=include_index)
