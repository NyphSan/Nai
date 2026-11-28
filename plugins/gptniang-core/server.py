"""Bounded stdio MCP adapter for the existing GPT娘 companion runtime."""
from __future__ import annotations

import argparse
import copy
from datetime import date
import json
from pathlib import Path
import re
import sys
from typing import Any, TextIO

MAX_LINE_BYTES = 1_048_576
MAX_RESULT_BYTES = 262_144
PROTOCOL_VERSION = "2024-11-05"
SERVER_VERSION = "1.2.1"
OWNER_TOOLS = {"gptniang_status", "gptniang_control", "gptniang_persona",
               "gptniang_owner_context", "gptniang_group_context", "gptniang_task_status"}
AGENT_TOOLS = {"gptniang_agent_open", "gptniang_agent_start", "gptniang_agent_list",
               "gptniang_agent_get", "gptniang_agent_cancel"}
GROUP_TOOLS = {"gptniang_status", "gptniang_persona", "gptniang_group_context", "gptniang_task_status"}


def _safe_error(code: str) -> dict[str, Any]:
    text = json.dumps({"status": "unavailable", "reason": code}, ensure_ascii=False, separators=(",", ":"))
    return {"content": [{"type": "text", "text": text}], "isError": True}


def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _valid_id(value: Any) -> bool:
    return type(value) in (str, int)


def _valid_protocol_version(value: Any) -> bool:
    if not isinstance(value, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is None:
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def _valid_client_info(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    for key, maximum in (("name", 128), ("version", 64)):
        field = value.get(key)
        if not isinstance(field, str) or not field.strip() or len(field) > maximum:
            return False
    return True


def _matches_schema(value: Any, schema: dict[str, Any]) -> bool:
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(value, dict):
            return False
        props = schema.get("properties", {})
        required = schema.get("required", [])
        if not isinstance(props, dict) or not isinstance(required, list):
            return False
        if schema.get("additionalProperties") is False and set(value) - set(props):
            return False
        if set(required) - set(value):
            return False
        return all(key not in props or _matches_schema(item, props[key]) for key, item in value.items())
    if kind == "string":
        if not isinstance(value, str):
            return False
        if "minLength" in schema and len(value) < schema["minLength"]:
            return False
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            return False
    elif kind == "integer":
        if type(value) is not int:
            return False
        if "minimum" in schema and value < schema["minimum"]:
            return False
        if "maximum" in schema and value > schema["maximum"]:
            return False
    elif kind == "boolean":
        if type(value) is not bool:
            return False
    elif kind == "array":
        if not isinstance(value, list):
            return False
        if "minItems" in schema and len(value) < schema["minItems"]:
            return False
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            return False
        item_schema = schema.get("items")
        if isinstance(item_schema, dict) and not all(_matches_schema(item, item_schema) for item in value):
            return False
    elif kind is not None:
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    return True


def _validate_specs(specs: Any, surface: str) -> list[dict[str, Any]]:
    if not isinstance(specs, list) or not 1 <= len(specs) <= len(OWNER_TOOLS | AGENT_TOOLS):
        raise ValueError("tool_specs_invalid")
    names: set[str] = set()
    result = []
    for spec in specs:
        if not isinstance(spec, dict):
            raise ValueError("tool_specs_invalid")
        name = spec.get("name")
        description = spec.get("description")
        schema = spec.get("inputSchema")
        if (not isinstance(name, str) or name not in (OWNER_TOOLS | AGENT_TOOLS) or name in names
                or not isinstance(description, str) or not description
                or not isinstance(schema, dict) or schema.get("type") != "object"
                or schema.get("additionalProperties") is not False):
            raise ValueError("tool_specs_invalid")
        names.add(name)
        annotations = spec.get("annotations")
        if annotations is None:
            annotations = {"readOnlyHint": name != "gptniang_control"}
        if (not isinstance(annotations, dict)
                or type(annotations.get("readOnlyHint")) is not bool
                or annotations["readOnlyHint"] != (name not in {"gptniang_control", "gptniang_agent_open", "gptniang_agent_start", "gptniang_agent_cancel"})):
            raise ValueError("tool_annotations_invalid")
        result.append({"name": name, "description": description, "inputSchema": schema,
                       "annotations": annotations})
    if surface == "owner" and names != OWNER_TOOLS | AGENT_TOOLS:
        raise ValueError("tool_specs_invalid")
    if surface == "group" and not {"gptniang_status", "gptniang_group_context", "gptniang_task_status"}.issubset(names):
        raise ValueError("tool_specs_invalid")
    if surface == "owner":
        return result
    group_result = []
    for item in result:
        if item["name"] not in GROUP_TOOLS:
            continue
        narrowed = copy.deepcopy(item)
        if narrowed["name"] == "gptniang_status":
            target = narrowed["inputSchema"].get("properties", {}).get("target")
            if not isinstance(target, dict) or "group" not in target.get("enum", []):
                raise ValueError("group_status_schema_invalid")
            target["enum"] = ["group"]
        group_result.append(narrowed)
    return group_result


class MCPServer:
    def __init__(self, bridge: Any, surface: str = "owner"):
        if surface not in {"owner", "group"}:
            raise ValueError("surface_invalid")
        self.bridge = bridge
        self.surface = surface
        self.specs = _validate_specs(bridge.tool_specs(), surface)
        self.by_name = {item["name"]: item for item in self.specs}
        self.initialize_succeeded = False
        self.initialized = False

    def _tool_call(self, params: dict[str, Any]) -> dict[str, Any]:
        if set(params) != {"name", "arguments"}:
            return _safe_error("arguments_invalid_shape")
        name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(name, str) or name not in self.by_name:
            return _safe_error("unknown_tool")
        if not isinstance(arguments, dict):
            return _safe_error("arguments_invalid_shape")
        schema = self.by_name[name]["inputSchema"]
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if (not isinstance(properties, dict) or not isinstance(required, list)
                or not _matches_schema(arguments, schema)
                or _json_size(arguments) > MAX_LINE_BYTES // 2):
            return _safe_error("arguments_invalid_shape")
        try:
            result = self.bridge.call(name, arguments)
            if not isinstance(result, dict) or _json_size(result) > MAX_RESULT_BYTES:
                return _safe_error("result_invalid_or_oversized")
            payload = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            return {"content": [{"type": "text", "text": payload}], "structuredContent": result,
                    "isError": result.get("status") in {"refused", "unavailable"}}
        except Exception:
            # Business adapters own safe error categorization; never expose exception text.
            return _safe_error("bridge_call_failed")

    def dispatch(self, request: Any) -> dict[str, Any] | None:
        invalid = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        if not isinstance(request, dict):
            return invalid
        if set(request) - {"jsonrpc", "id", "method", "params"}:
            return invalid
        has_id = "id" in request
        method = request.get("method")
        request_id = request.get("id")
        if has_id:
            if not _valid_id(request_id) or request.get("jsonrpc") != "2.0" or not isinstance(method, str):
                return invalid
        elif request.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return invalid
        raw_params = request.get("params", {})
        if not isinstance(raw_params, dict):
            if has_id:
                return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Invalid params"}}
            return invalid
        params = dict(raw_params)
        if "_meta" in params:
            meta = params["_meta"]
            if not isinstance(meta, dict) or _json_size(meta) > MAX_LINE_BYTES:
                if has_id:
                    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Invalid params"}}
                return invalid
            params.pop("_meta")
        if not has_id:
            if (set(request) <= {"jsonrpc", "method", "params"}
                    and method == "notifications/initialized" and not params
                    and self.initialize_succeeded):
                self.initialized = True
                return None
            if (set(request) <= {"jsonrpc", "method", "params"}
                    and method in {"notifications/cancelled", "notifications/progress"}):
                return None
            return invalid
        if method == "initialize":
            if (set(params) - {"protocolVersion", "capabilities", "clientInfo"}
                    or not {"protocolVersion", "capabilities", "clientInfo"}.issubset(params)
                    or not _valid_protocol_version(params.get("protocolVersion"))
                    or not isinstance(params.get("capabilities"), dict)
                    or not _valid_client_info(params.get("clientInfo"))):
                response = {"error": {"code": -32602, "message": "Invalid params"}}
            else:
                self.initialize_succeeded = True
                # This adapter implements the legacy protocol surface; valid unsupported date versions
                # negotiate the one version this server actually supports.
                response = {"result": {"protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "gptniang-core", "version": SERVER_VERSION},
                    "instructions": "Bound local companion tools. Calls use the configured owner/group surface and existing runtime; no service starts during initialization."}}
        elif method == "ping":
            response = {"error": {"code": -32602, "message": "Invalid params"}} if params else {"result": {}}
        elif method == "tools/list":
            if params:
                response = {"error": {"code": -32602, "message": "Invalid params"}}
            else:
                response = {"result": {"tools": self.specs}}
        elif method == "tools/call":
            if not self.initialized:
                response = {"result": _safe_error("initialize_required")}
            else:
                response = {"result": self._tool_call(params)}
        elif method.startswith("notifications/"):
            response = {"error": {"code": -32600, "message": "Invalid Request"}}
        else:
            response = {"error": {"code": -32601, "message": "Method not found"}}
        return {"jsonrpc": "2.0", "id": request_id, **response}


def run_stdio(server: MCPServer, reader: TextIO | None = None, writer: TextIO | None = None) -> int:
    reader = reader or sys.stdin
    writer = writer or sys.stdout
    while True:
        raw = reader.buffer.readline(MAX_LINE_BYTES + 1) if hasattr(reader, "buffer") else reader.readline(MAX_LINE_BYTES + 1)
        if not raw:
            return 0
        raw_bytes = raw if isinstance(raw, bytes) else raw.encode("utf-8", errors="replace")
        too_large = len(raw_bytes) > MAX_LINE_BYTES
        if too_large:
            # Drain the remainder of one oversized JSONL frame in bounded chunks.
            while not raw_bytes.endswith(b"\n"):
                tail = reader.buffer.readline(MAX_LINE_BYTES + 1) if hasattr(reader, "buffer") else reader.readline(MAX_LINE_BYTES + 1)
                if not tail:
                    break
                raw_bytes = tail if isinstance(tail, bytes) else tail.encode("utf-8", errors="replace")
        if too_large or not raw_bytes.endswith(b"\n"):
            output = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            try:
                request = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                output = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            else:
                output = server.dispatch(request)
        if output is not None:
            writer.write(json.dumps(output, ensure_ascii=False, separators=(",", ":")) + "\n")
            writer.flush()


def _load_bridge(project_root: Path, profile_root: Path, surface: str, route: str | None):
    from bridge import CompanionBridge
    return CompanionBridge(project_root, profile_root, surface=surface, bound_route=route)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--profile-root", required=True)
    parser.add_argument("--surface", choices=("owner", "group"), default="owner")
    parser.add_argument("--route")
    args = parser.parse_args(argv)
    route_valid = args.route is None or (len(args.route) <= 64 and re.fullmatch(r"[A-Za-z0-9._-]+", args.route) is not None)
    if (not route_valid or args.surface == "owner" and args.route is not None
            or args.surface == "group" and not args.route):
        print(json.dumps({"error": "startup_binding_invalid"}), file=sys.stderr, flush=True)
        return 2
    try:
        project_root = Path(args.project_root).resolve(strict=True)
        profile_root = Path(args.profile_root).resolve(strict=True)
        if not project_root.is_dir() or not profile_root.is_dir():
            raise ValueError("root_not_directory")
        server = MCPServer(_load_bridge(project_root, profile_root, args.surface, args.route), surface=args.surface)
    except Exception:
        print(json.dumps({"error": "startup_configuration_invalid"}), file=sys.stderr, flush=True)
        return 2
    return run_stdio(server)


if __name__ == "__main__":
    raise SystemExit(main())
