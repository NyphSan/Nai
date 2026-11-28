"""Small local stdio client for validating the packaged GPT娘 MCP server; no model calls."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

PROJECT_ROOT = Path("C:/dev/Nai")
PROFILE_ROOT = PROJECT_ROOT / "outputs/2026-10-27-gpt-companion-roadmap/runtime-data"
SERVER = Path(__file__).with_name("server.py")


def invoke(*, surface: str, route: str | None, method: str, tool: str | None, arguments: dict | None):
    route_valid = route is None or (len(route) <= 64 and re.fullmatch(r"[A-Za-z0-9._-]+", route) is not None)
    if (not route_valid or surface == "owner" and route is not None
            or surface == "group" and not route):
        raise ValueError("startup_binding_invalid")
    plugin_root = Path(__file__).resolve().parent
    config = json.loads((plugin_root / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["gptniang_core"]
    command = [config["command"], *config["args"]]
    command[command.index("--surface") + 1] = surface
    cwd = Path(config["cwd"])
    if not cwd.is_absolute():
        cwd = plugin_root / cwd
    if route:
        command.extend(["--route", route])
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "gptniang-core-local-client", "version": "1.2.1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]
    call_id = 2
    params: dict = {}
    if method == "tools/list":
        requests.append({"jsonrpc": "2.0", "id": call_id, "method": "tools/list", "params": {}})
    else:
        requests.append({"jsonrpc": "2.0", "id": call_id, "method": "tools/call",
                         "params": {"name": tool, "arguments": arguments or {}}})
    payload = "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in requests)
    completed = subprocess.run(command, cwd=cwd, input=payload, text=True, encoding="utf-8",
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=False)
    if completed.returncode != 0:
        raise RuntimeError("mcp_server_unavailable")
    responses = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
    if len(responses) != 2 or responses[0].get("id") != 1 or responses[1].get("id") != call_id:
        raise RuntimeError("mcp_response_invalid")
    return responses[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--surface", choices=("owner", "group"), default="owner")
    parser.add_argument("--route")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--tool")
    parser.add_argument("--arguments", default="{}", help="JSON object; not echoed separately")
    args = parser.parse_args()
    try:
        arguments = json.loads(args.arguments)
        if not isinstance(arguments, dict):
            raise ValueError("arguments_invalid_shape")
        if args.list == bool(args.tool):
            raise ValueError("select_list_or_tool")
        response = invoke(surface=args.surface, route=args.route,
                          method="tools/list" if args.list else "tools/call", tool=args.tool, arguments=arguments)
        print(json.dumps(response, ensure_ascii=False, separators=(",", ":")))
        return 0
    except Exception as exc:
        code = str(exc) if str(exc) in {"startup_binding_invalid", "arguments_invalid_shape", "select_list_or_tool"} else "local_client_failed"
        print(json.dumps({"error": code}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
