#!/usr/bin/env python3
"""Inspect the Codex CLI's serialized Responses tool table against a local mock.

This is a bounded diagnostic probe, not a model call or a companion runtime.
Only the explicit executable path, allowlisted child environment, and fixed
127.0.0.1 provider are used. Request prompts and headers are never persisted.
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlsplit


FIXED_PROMPT = "Return exactly LOCAL_PROBE_OK."
MOCK_REPLY = "LOCAL_PROBE_OK"
MAX_RUNTIME_SECONDS = 30
MAX_REQUEST_BYTES = 2 * 1024 * 1024
DEFAULT_MODEL = "local-probe-model"
REAL_HOME_PROFILE = "real-home"
ISOLATED_PROFILE = "isolated"

# Mirrors the explicit feature/config switches in the official temporary
# structured request implementation. This is intentionally not described as a
# complete tool-deny mechanism; the request's actual tools field is inspected.
OFFICIAL_FEATURES_DISABLED = (
    "apps",
    "code_mode",
    "code_mode_only",
    "context_management",
    "current_time_reminder",
    "deferred_executor",
    "enable_fanout",
    "goals",
    "hooks",
    "image_generation",
    "memories",
    "multi_agent",
    "multi_agent_v2",
    "plugins",
    "request_permissions_tool",
    "shell_snapshot",
    "shell_tool",
    "standalone_web_search",
    "token_budget",
    "tool_suggest",
    "unified_exec",
    "view_image",
)
OFFICIAL_CONFIG_DISABLED = (
    "cloud.skills.enabled=false",
    "skills.include_instructions=false",
    "tools.experimental_request_user_input.enabled=false",
    "tools.update_plan.enabled=false",
    'web_search="disabled"',
    "mcp_servers={}",
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest().upper()


def resolve_cli(cli: str | None = None) -> Path:
    selected = cli or shutil.which("codex")
    if not selected:
        raise FileNotFoundError("codex CLI not found on PATH")
    path = Path(selected).expanduser().resolve(strict=True)
    if not path.is_file():
        raise FileNotFoundError("codex CLI path is not a file")
    return path


def build_child_env(temp_root: Path, profile: str = ISOLATED_PROFILE) -> dict[str, str]:
    """Build a fresh environment without copying ambient credentials/config."""
    temp_home = temp_root / "empty-codex-home"
    temp_home.mkdir(parents=True, exist_ok=True)
    if profile == ISOLATED_PROFILE:
        env = {
            "CODEX_HOME": str(temp_home),
            "HOME": str(temp_home),
            "USERPROFILE": str(temp_home),
            "TEMP": str(temp_root),
            "TMP": str(temp_root),
        }
    elif profile == REAL_HOME_PROFILE:
        home = os.environ.get("HOME") or os.environ.get("USERPROFILE")
        userprofile = os.environ.get("USERPROFILE") or home
        if not home or not userprofile:
            raise RuntimeError("real-home profile requires HOME or USERPROFILE")
        codex_home = os.environ.get("CODEX_HOME") or str(Path(home) / ".codex")
        env = {
            "CODEX_HOME": codex_home,
            "HOME": home,
            "USERPROFILE": userprofile,
            "TEMP": str(temp_root),
            "TMP": str(temp_root),
        }
    else:
        raise ValueError("profile must be isolated or real-home")
    # Windows process creation requires SystemRoot. This value is copied only
    # as an OS runtime prerequisite, never inspected or included in the report.
    if os.name == "nt":
        system_root = os.environ.get("SYSTEMROOT")
        if system_root:
            env["SYSTEMROOT"] = system_root
    return env


def build_argv(cli_path: Path, base_url: str, cwd: Path, model: str = DEFAULT_MODEL) -> list[str]:
    parsed = urlsplit(base_url)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port:
        raise ValueError("mock provider must be an explicit loopback HTTP URL")
    argv = [
        str(cli_path),
        "exec",
        "--json",
        "--ephemeral",
        "--ignore-user-config",
        "--skip-git-repo-check",
        "--cd",
        str(cwd),
        "--sandbox",
        "read-only",
    ]
    for feature in OFFICIAL_FEATURES_DISABLED:
        argv.extend(("--disable", feature))
    argv.extend(("--config", f"model_provider=local_probe"))
    argv.extend(("--config", 'model_providers.local_probe.name="Local Probe"'))
    argv.extend(("--config", f'model_providers.local_probe.base_url="{base_url}"'))
    argv.extend(("--config", 'model_providers.local_probe.wire_api="responses"'))
    argv.extend(("--config", "model_providers.local_probe.requires_openai_auth=false"))
    argv.extend(("--config", "model_providers.local_probe.request_max_retries=0"))
    for override in OFFICIAL_CONFIG_DISABLED:
        argv.extend(("--config", override))
    if not model or any(char.isspace() for char in model):
        raise ValueError("model must be a non-empty single CLI argument")
    argv.extend(("--model", model, "-"))
    return argv


def project_tools(payload: dict[str, Any]) -> list[dict[str, str]]:
    """Keep only the observable tool name/type; discard all other request data."""
    raw_tools = payload.get("tools", [])
    if not isinstance(raw_tools, list):
        return [{"name": "<invalid-tools-field>", "type": "<invalid>"}]
    projected: list[dict[str, str]] = []
    for item in raw_tools:
        if not isinstance(item, dict):
            projected.append({"name": "<invalid-tool-entry>", "type": "<invalid>"})
            continue
        name = item.get("name")
        tool_type = item.get("type")
        projected.append({
            "name": name if isinstance(name, str) else "<unnamed>",
            "type": tool_type if isinstance(tool_type, str) else "<unspecified>",
        })
    return projected


def launch_cli(argv: list[str], cwd: Path, env: dict[str, str]) -> subprocess.Popen[bytes]:
    if not isinstance(argv, list) or not all(isinstance(part, str) for part in argv):
        raise TypeError("CLI must be launched with a string argument list")
    return subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
    )


def make_sse_body() -> bytes:
    response = {
        "id": "resp_local_probe",
        "object": "response",
        "status": "completed",
        "model": "local-probe-model",
        "output": [{
            "id": "msg_local_probe",
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": MOCK_REPLY, "annotations": []}],
        }],
        "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    }
    events = [
        ("response.created", {"type": "response.created", "response": {"id": "resp_local_probe", "object": "response", "status": "in_progress", "output": []}}),
        ("response.output_item.added", {"type": "response.output_item.added", "output_index": 0, "item": {"id": "msg_local_probe", "type": "message", "status": "in_progress", "role": "assistant", "content": []}}),
        ("response.content_part.added", {"type": "response.content_part.added", "item_id": "msg_local_probe", "output_index": 0, "content_index": 0, "part": {"type": "output_text", "text": "", "annotations": []}}),
        ("response.output_text.delta", {"type": "response.output_text.delta", "item_id": "msg_local_probe", "output_index": 0, "content_index": 0, "delta": MOCK_REPLY}),
        ("response.output_text.done", {"type": "response.output_text.done", "item_id": "msg_local_probe", "output_index": 0, "content_index": 0, "text": MOCK_REPLY}),
        ("response.content_part.done", {"type": "response.content_part.done", "item_id": "msg_local_probe", "output_index": 0, "content_index": 0, "part": {"type": "output_text", "text": MOCK_REPLY, "annotations": []}}),
        ("response.output_item.done", {"type": "response.output_item.done", "output_index": 0, "item": response["output"][0]}),
        ("response.completed", {"type": "response.completed", "response": response}),
    ]
    return b"".join(
        f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n".encode("utf-8")
        for name, data in events
    ) + b"data: [DONE]\n\n"


class ProbeState:
    def __init__(self) -> None:
        self.request_count = 0
        self.tools: list[dict[str, str]] | None = None
        self.invalid_request = False
        self.authorization_present = False
        self._lock = threading.Lock()

    def observe(self, payload: dict[str, Any], authorization_present: bool = False) -> bool:
        with self._lock:
            self.request_count += 1
            self.authorization_present = self.authorization_present or authorization_present
            if self.request_count != 1:
                return False
            self.tools = project_tools(payload)
            self.invalid_request = not isinstance(payload.get("tools", []), list)
            return not authorization_present and not self.invalid_request


def make_handler(state: ProbeState) -> type[http.server.BaseHTTPRequestHandler]:
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, _format: str, *_args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            if self.path != "/v1/responses":
                self.send_error(404)
                return
            try:
                raw_length = self.headers.get("Content-Length", "")
                length = int(raw_length)
                if not 0 <= length <= MAX_REQUEST_BYTES:
                    raise ValueError("request size out of bounds")
                body = self.rfile.read(length)
                payload = json.loads(body.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("request must be a JSON object")
            except (ValueError, UnicodeError, json.JSONDecodeError):
                state.invalid_request = True
                self.send_error(400)
                return
            authorization_present = "Authorization" in self.headers
            accepted = state.observe(payload, authorization_present=authorization_present)
            if not accepted:
                self.send_error(401 if state.authorization_present else 400 if state.invalid_request else 409)
                return
            response = make_sse_body()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            try:
                self.wfile.write(response)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

    return Handler


def serve_probe(state: ProbeState) -> tuple[http.server.ThreadingHTTPServer, threading.Thread, str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    server.daemon_threads = True
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, name="local-model-probe", daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}/v1"


def classify_tool(name: str, tool_type: str) -> str:
    value = f"{name} {tool_type}".casefold()
    categories = (
        ("mcp", ("mcp",)),
        ("external_network_or_search", ("web", "browser", "search", "fetch", "http", "network")),
        ("execution_or_write", ("shell", "exec", "command", "patch", "write", "file", "computer", "image")),
        ("dispatch_or_agent_control", ("agent", "delegate", "spawn", "task", "thread", "dispatch", "handoff")),
    )
    for label, markers in categories:
        if any(marker in value for marker in markers):
            return label
    return "other_or_internal_review"


def run_probe(
    cli: str | None,
    package_dir: Path,
    timeout: int = MAX_RUNTIME_SECONDS,
    profile: str = ISOLATED_PROFILE,
    model: str = DEFAULT_MODEL,
) -> dict[str, Any]:
    if not 1 <= timeout <= MAX_RUNTIME_SECONDS:
        raise ValueError(f"timeout must be 1..{MAX_RUNTIME_SECONDS} seconds")
    executable = resolve_cli(cli)
    executable_hash = sha256_file(executable)
    package_dir = package_dir.resolve()

    with tempfile.TemporaryDirectory(prefix=".model-probe-", dir=package_dir) as temp_name:
        temp_root = Path(temp_name)
        work = temp_root / "work"
        work.mkdir()
        child_env = build_child_env(temp_root, profile)
        state = ProbeState()
        server, _server_thread, base_url = serve_probe(state)
        try:
            version_run = subprocess.run(
                [str(executable), "--version"],
                cwd=work,
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                timeout=5,
                check=False,
            )
            version_text = (version_run.stdout or version_run.stderr).decode("utf-8", errors="replace").strip()
            argv = build_argv(executable, base_url, work, model=model)
            proc = launch_cli(argv, work, child_env)
            timed_out = False
            try:
                stdout, _stderr = proc.communicate(FIXED_PROMPT.encode("utf-8"), timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                proc.kill()
                stdout, _stderr = proc.communicate(timeout=5)
            output_marker_seen = MOCK_REPLY.encode("ascii") in stdout
            process_exit = proc.returncode
        finally:
            server.shutdown()
            server.server_close()

    tools = state.tools or []
    categorized = [dict(item, category=classify_tool(item["name"], item["type"])) for item in tools]
    high_risk = [item for item in categorized if item["category"] != "other_or_internal_review"]
    result_state = (
        "blocked_authorization_header"
        if state.authorization_present
        else "observed" if state.request_count == 1 and not timed_out and not state.invalid_request
        else "incomplete"
    )
    return {
        "schema": "codex-local-model-probe-v1",
        "backend": "mock/no model",
        "probe_result": result_state,
        "profile": profile,
        "model_name": model,
        "cli": {
            "path": str(executable),
            "sha256": executable_hash,
            "version": version_text if version_run.returncode == 0 else "version-query-failed",
            "version_query_exit_code": version_run.returncode,
        },
        "execution": {
            "exit_code": process_exit,
            "timed_out": timed_out,
            "request_count": state.request_count,
            "mock_output_marker_seen": output_marker_seen,
            "authorization_header_present": state.authorization_present,
            "cwd_was_empty_temp_directory": True,
            "code_home_was_empty_temp_directory": profile == ISOLATED_PROFILE,
            "code_home_real_profile_used": profile == REAL_HOME_PROFILE,
            "ignore_user_config": True,
            "ambient_environment_bulk_copied": False,
            "windows_systemroot_forwarded": os.name == "nt",
            "real_home_variables_forwarded_to_cli": profile == REAL_HOME_PROFILE,
            "network_scope": "in-process HTTP mock bound to 127.0.0.1 only",
        },
        "disabled_items": {
            "official_source_features": list(OFFICIAL_FEATURES_DISABLED),
            "official_source_config_overrides": list(OFFICIAL_CONFIG_DISABLED),
            "additional_cli_controls": ["--ignore-user-config", "--ephemeral", "--sandbox read-only", f"-m {model}"],
        },
        "cli_arguments": argv[1:],
        "observed_tools": categorized,
        "assessment": {
            "external_or_execution_capability_observed": bool(high_risk),
            "tool_names_are_not_a_complete_isolation_proof": True,
            "mock_reply_is_not_a_model_response": True,
            "followup": "root review required; do not use unattended unless each observed capability is judged safe",
        },
        "request_metadata_saved": ["tools.name", "tools.type"],
        "request_prompt_or_headers_saved": False,
        "authorization_value_saved": False,
        "actual_model_invoked": False,
        "environment_profile_notes": [
            "isolated uses a newly created empty CODEX_HOME/HOME/USERPROFILE",
            "real-home forwards only HOME/USERPROFILE/CODEX_HOME path values to the CLI; script does not parse configuration or authentication files",
            "real-home CLI may perform its normal internal cache/log writes; the probe does not modify those files itself",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", help="explicit Codex CLI executable; defaults to PATH lookup")
    parser.add_argument("--package-dir", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--timeout", type=int, default=MAX_RUNTIME_SECONDS)
    parser.add_argument("--profile", choices=(ISOLATED_PROFILE, REAL_HOME_PROFILE), default=ISOLATED_PROFILE)
    parser.add_argument("--model", default=DEFAULT_MODEL, help="explicit model name sent only as a CLI argument; default local-probe-model")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    default_report = "MODEL-PROBE-REAL-HOME.json" if args.profile == REAL_HOME_PROFILE else "MODEL-PROBE.json"
    report_path = (args.report or Path(__file__).resolve().with_name(default_report)).resolve()
    package_dir = args.package_dir.resolve()
    try:
        result = run_probe(args.cli, package_dir, args.timeout, profile=args.profile, model=args.model)
        report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"report": str(report_path), "probe_result": result["probe_result"], "request_count": result["execution"]["request_count"]}, ensure_ascii=False))
        return 0 if result["probe_result"] == "observed" else 2
    except Exception as exc:
        # Keep failures terse; never echo subprocess output, request data, or env.
        print(f"model probe failed: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
