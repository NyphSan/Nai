"""Bounded app-server transport for the existing character's scoped QQ tools.

The original worker remains the only sender and durable job owner. This module
is transport, not a persona, memory system, QQ consumer, or retry scheduler.
"""
from __future__ import annotations

import base64
import binascii
import io
import json
import logging
import os
import queue
import re
import stat
import threading
import time
from pathlib import Path

import companion_model as common
from companion_media_input import MAX_IMAGE_BYTES, MAX_TASK_RESULT_IMAGE_BYTES, MAX_TOTAL_IMAGE_BYTES

SERVER = "character_bridge"
TOOL_NAMES = {"qq_get_prompt", "qq_reply", "qq_close_conversation", "qq_start_task", "qq_memory"}
NATIVE_TOOL_NAMES = TOOL_NAMES | {"qq_find_stickers", "qq_find_attachments", "qq_collect_sticker",
                                  "qq_task_preview", "qq_action_status"}
# The native runtime's fixed instructions already consumed ~17k tokens in the
# observed production turn. A 16k trigger repeatedly compacted before any
# terminal action. Keep a finite window with room for the scene and tool result.
SHARED_CONTEXT_WINDOW_CAP = 500000
SHARED_COMPACT_FRACTION = 0.80
MODEL_CACHE_PATH = Path.home() / ".codex" / "models_cache.json"
MODEL_CACHE_MAX_BYTES = 1024 * 1024
THREAD_SOURCE_LABELS = {"QQ", "QQ群", "QQ私聊"}


def _task_preview_item(preview):
    if not isinstance(preview, dict) or set(preview) != {"mime_type", "data_base64"}:
        return None
    mime, encoded = preview["mime_type"], preview["data_base64"]
    signatures = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}
    if (not isinstance(mime, str) or mime not in signatures
            or not isinstance(encoded, str) or len(encoded) > 4 * 1024 * 1024):
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return None
    if len(data) > 3 * 1024 * 1024 or not data.startswith(signatures[mime]):
        return None
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > 16_000_000 or image.format != {"image/png":"PNG","image/jpeg":"JPEG"}[mime]:
                return None
            image.load()
            # The app server can echo tool output in item events; keep them below
            # the existing JSONL limit instead of enlarging all runtime budgets.
            if len(data) > 128 * 1024:
                preview = ImageOps.exif_transpose(image).convert("RGB")
                preview.thumbnail((900, 900))
                for quality in (85, 72, 58, 44):
                    buffer = io.BytesIO()
                    preview.save(buffer, format="JPEG", quality=quality)
                    if buffer.tell() <= 128 * 1024:
                        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
                        mime = "image/jpeg"
                        break
                else:
                    return None
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    return {"type": "inputImage", "imageUrl": f"data:{mime};base64,{encoded}"}


def _turn_start_id(result):
    """Return the native turn ID only when the turn/start response proves it."""
    if not isinstance(result, dict):
        raise common.SafeFailure("cli_protocol_invalid")
    turn = result.get("turn")
    turn_id = turn.get("id") if isinstance(turn, dict) else None
    if not isinstance(turn_id, str) or not turn_id:
        raise common.SafeFailure("cli_protocol_invalid")
    return turn_id


def build_argv(cli: Path, model: str, effort: str) -> list[str]:
    if model != common.REQUIRED_MODEL or not isinstance(effort, str) or effort not in common.ALLOWED_EFFORTS:
        raise common.SafeFailure("model_config_invalid")
    probe = common._probe_module()
    argv = [str(cli), "app-server", "--stdio"]
    for name in probe.OFFICIAL_FEATURES_DISABLED:
        argv.extend(["--disable", name])
    for value in probe.OFFICIAL_CONFIG_DISABLED:
        argv.extend(["--config", value])
    argv.extend(["--config", "project_doc_max_bytes=0", "--config", 'approval_policy="never"',
                 "--config", 'model_provider="openai"',
                 "--config", "model=" + json.dumps(model), "--config", "model_reasoning_effort=" + json.dumps(effort)])
    return argv


class Client:
    def __init__(self, proc, deadline, sink):
        self.proc, self.deadline, self.sink = proc, deadline, sink
        self.messages = queue.Queue()
        self.sequence, self.thread_id, self.turn_id = 0, None, None
        self.confirmed_turn_id = None
        self.completed = False
        self.terminal_kind = "none"
        self.collector = common.CharacterActionCollector(sink)
        self.emitted_thread, self.emitted_turn = False, False
        def read():
            total = 0
            try:
                while True:
                    line = proc.stdout.readline(common.MAX_EVENT_LINE_BYTES + 1)
                    if not line: break
                    total += len(line)
                    if len(line) > common.MAX_EVENT_LINE_BYTES or total > common.MAX_CLI_OUTPUT_BYTES:
                        self.messages.put(common.SafeFailure("cli_output_too_large")); return
                    self.messages.put(json.loads(line))
            except Exception:
                self.messages.put(common.SafeFailure("cli_protocol_invalid"))
            finally:
                self.messages.put(None)
        threading.Thread(target=read, daemon=True).start()

    def write(self, value):
        self.proc.stdin.write((json.dumps(value, ensure_ascii=False) + "\n").encode())
        self.proc.stdin.flush()

    def next(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0: raise common.SafeFailure("timeout")
        try: value = self.messages.get(timeout=remaining)
        except queue.Empty: raise common.SafeFailure("timeout") from None
        if value is None: raise common.SafeFailure("cli_incomplete")
        if isinstance(value, Exception): raise value
        if not isinstance(value, dict): raise common.SafeFailure("cli_protocol_invalid")
        return value

    def request(self, method, params):
        try:
            self.sequence += 1; key = self.sequence
            deferred = [] if method == "turn/start" else None
            self.write({"id": key, "method": method, "params": params})
            while True:
                value = self.next()
                if value.get("id") == key and "method" not in value:
                    if value.get("error"):
                        error = value.get("error")
                        requested_thread = params.get("threadId") if method == "thread/resume" else None
                        archived = (isinstance(requested_thread, str)
                            and re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", requested_thread)
                            and isinstance(error, dict) and type(error.get("code")) is int and error.get("code") == -32600
                            and isinstance(error.get("message"), str)
                            and re.match(r"^session ([0-9a-fA-F-]{36}) is archived(?:\.|$)", error["message"]) is not None
                            and re.match(r"^session ([0-9a-fA-F-]{36}) is archived(?:\.|$)", error["message"]).group(1).lower() == requested_thread.lower())
                        if archived:
                            raise common.SafeFailure("native_thread_archived")
                        raise common.SafeFailure("cli_start_failed")
                    result = value.get("result", {})
                    if deferred is not None:
                        self.confirmed_turn_id = _turn_start_id(result)
                        self.turn_id = self.confirmed_turn_id
                        if (isinstance(self, NativeActionClient)
                                and self.task_preview_binding is not None
                                ):
                            self.register_task_preview_after_turn_start(
                                self.task_preview_binding, self.confirmed_turn_id, params,
                                self.task_preview_input_path)
                        for notification in deferred:
                            self.notification(notification)
                    return result
                if deferred is not None:
                    deferred.append(value)
                else:
                    self.notification(value)
        except Exception as failure:
            # Record only the protocol stage, never request/error bodies.
            failure.phase = method
            raise

    def emit(self, value):
        self.collector.consume_bytes((json.dumps(value) + "\n").encode())
        if self.collector.failure: raise common.SafeFailure(self.collector.failure)

    def notification(self, value):
        method, params = value.get("method"), value.get("params", {})
        if not isinstance(params, dict): raise common.SafeFailure("cli_protocol_invalid")
        if "id" in value and method:
            self.write({"id": value["id"], "error": {"code": -32601, "message": "character_runtime_capability_refused"}})
            raise common.SafeFailure("unexpected_capability")
        if method == "thread/started":
            thread_id = params.get("thread", {}).get("id")
            if self.thread_id is not None and thread_id != self.thread_id: raise common.SafeFailure("cli_protocol_invalid")
            self.thread_id = thread_id
            if not self.emitted_thread:
                self.emit({"type": "thread.started", "thread_id": thread_id}); self.emitted_thread = True
        elif method == "turn/started":
            if params.get("threadId") != self.thread_id: raise common.SafeFailure("foreign_session")
            turn = params.get("turn")
            turn_id = turn.get("id") if isinstance(turn, dict) else None
            if (not isinstance(turn_id, str) or not turn_id
                    or self.confirmed_turn_id is None or turn_id != self.confirmed_turn_id):
                raise common.SafeFailure("foreign_session")
            self.turn_id = self.confirmed_turn_id
            if not self.emitted_turn:
                self.emit({"type": "turn.started", "turn_id": self.turn_id}); self.emitted_turn = True
        elif method in {"item/started", "item/completed"}:
            if params.get("threadId") != self.thread_id or params.get("turnId") != self.turn_id:
                raise common.SafeFailure("foreign_session")
            item = params.get("item", {}); kind = item.get("type")
            if kind == "userMessage": return
            if kind == "mcpToolCall":
                item = {"type": "mcp_tool_call", "server": item.get("server"), "tool": item.get("tool")}
            elif kind == "agentMessage": item = {"type": "agent_message", "text": item.get("text", "")}
            elif kind in {"reasoning", "reasoningSummary"}: item = {"type": "reasoning"}
            else: raise common.SafeFailure("unexpected_capability")
            self.emit({"type": "item.started" if method.endswith("started") else "item.completed", "item": item})
        elif method == "turn/completed":
            if params.get("threadId") != self.thread_id or params.get("turn", {}).get("id") != self.confirmed_turn_id:
                raise common.SafeFailure("foreign_session")
            if params["turn"].get("status") != "completed":
                self.terminal_kind = "non_completed"
                raise common.SafeFailure("cli_turn_failed")
            self.terminal_kind = "completed"
            self.emit({"type": "turn.completed"}); self.completed = True
        elif method == "error":
            self.terminal_kind = "error"
            raise common.SafeFailure("cli_turn_failed")


def effective_servers(config):
    raw = config.get("mcp_servers", config.get("mcpServers"))
    if not isinstance(raw, dict): raise common.SafeFailure("config_invalid")
    for name, entry in raw.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) or not isinstance(entry, dict) or type(entry.get("enabled")) is not bool:
            raise common.SafeFailure("config_invalid")
    return raw


def _unique_json_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate_json_key")
        value[key] = item
    return value


def _model_context_overrides(model, cache_path=None):
    """Use only exact-slug context metadata from the bounded local Codex cache.

    An unavailable or malformed cache means no thread-level context override;
    the host keeps its own default instead of inheriting the old fixed window.
    """
    if not isinstance(model, str) or not model or len(model) > 128:
        return {}
    path = MODEL_CACHE_PATH if cache_path is None else Path(cache_path)
    try:
        if path.is_symlink():
            return {}
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or info.st_size > MODEL_CACHE_MAX_BYTES:
            return {}
        cache = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_json_object)
    except (OSError, UnicodeError, ValueError, TypeError):
        return {}
    models = cache.get("models") if isinstance(cache, dict) else None
    if not isinstance(models, list):
        return {}
    matches = [item for item in models if isinstance(item, dict) and item.get("slug") == model]
    if len(matches) != 1:
        return {}
    metadata = matches[0]
    context_window = metadata.get("context_window")
    max_context_window = metadata.get("max_context_window")
    effective_percent = metadata.get("effective_context_window_percent")
    if (type(context_window) is not int or context_window <= 0
            or type(max_context_window) is not int or max_context_window <= 0
            or type(effective_percent) not in (int, float) or not 1 <= effective_percent <= 100):
        return {}
    capacity = min(context_window, max_context_window, SHARED_CONTEXT_WINDOW_CAP)
    effective_capacity = int(capacity * effective_percent / 100)
    compact_at = int(effective_capacity * SHARED_COMPACT_FRACTION)
    if effective_capacity <= 0 or compact_at <= 0 or compact_at >= effective_capacity:
        return {}
    return {"model_context_window": capacity, "model_auto_compact_token_limit": compact_at}


def shared_thread_config(servers, provider="openai", *, model=None, cache_path=None):
    """Thread-only restrictions; never mutate shared host defaults."""
    # Reuse the same validated names and feature set as the dedicated runner.
    effective_servers({"mcp_servers": servers})
    if provider not in {"openai", "local_probe"}:
        raise common.SafeFailure("config_invalid")
    probe = common._probe_module()
    config = {"features." + name: False for name in probe.OFFICIAL_FEATURES_DISABLED}
    config.update({"project_doc_max_bytes": 0, "web_search": "disabled",
                   "model_provider": provider,
                   "cloud.skills.enabled": False, "skills.include_instructions": False,
                   "tools.experimental_request_user_input.enabled": False,
                   "tools.update_plan.enabled": False})
    config.update(_model_context_overrides(model, cache_path))
    for name in servers:
        config["mcp_servers." + name + ".enabled"] = False
    return config


class NativeActionClient(Client):
    """Native tool callbacks still invoke the original fixed-job action bridge."""
    def __init__(self, proc, deadline, sink, actions, *, task_preview_binding=None, task_preview_input_path=None):
        super().__init__(proc, deadline, sink)
        self.actions = actions
        self.task_preview_binding = task_preview_binding
        self.task_preview_input_path = task_preview_input_path
        self.action_closed = False
        self.action_outcome = None

    def register_task_preview_after_turn_start(self, binding, turn_id, params, expected_path):
        return register_task_preview_transport(self.actions, binding, turn_id, params, expected_path)

    def notification(self, value):
        method, params = value.get("method"), value.get("params", {})
        if method == "thread/tokenUsage/updated" and isinstance(params, dict):
            if params.get("threadId") != self.thread_id:
                raise common.SafeFailure("foreign_session")
            window = params.get("tokenUsage", {}).get("modelContextWindow")
            if type(window) is int and callable(getattr(self, "on_context_window", None)):
                self.on_context_window(window)
            return
        if method == "item/tool/call" and "id" in value:
            if (isinstance(value["id"], bool) or not isinstance(value["id"], (str, int))
                    or not isinstance(params, dict) or params.get("threadId") != self.thread_id
                    or params.get("turnId") != self.turn_id or not self.thread_id or not self.turn_id):
                raise common.SafeFailure("foreign_session")
            name, arguments = params.get("tool"), params.get("arguments")
            if (name not in NATIVE_TOOL_NAMES or name == "qq_action_status" and not getattr(self.actions, "action_status_enabled", False)
                    or name == "qq_find_attachments" and not getattr(self.actions, "attachment_lookup", False)
                    or not isinstance(arguments, dict)):
                raise common.SafeFailure("unexpected_capability")
            if self.action_closed:
                result = {"status": "refused", "reason": "turn_already_closed"}
            else:
                try:
                    if getattr(self.actions, "protocol", "1") == "2":
                        result = self.actions.call(name, arguments, tool_call_id=str(value["id"]))
                    else:
                        result = self.actions.call(name, arguments)
                except ValueError as error:
                    # Argument validation runs before the worker receives the action.
                    if name not in {"qq_memory", "qq_reply", "qq_find_stickers", "qq_find_attachments",
                                    "qq_collect_sticker", "qq_task_preview"} or str(error) != "arguments_invalid":
                        raise
                    hint = ("按qq_memory操作说明补全必填字段；propose/confirm/correct/reject需要reason。"
                            if name == "qq_memory" else "按当前现场选择有效回复参数。")
                    result = {"status": "refused", "code": "arguments_invalid", "hint": hint}
            image_item = None
            if name == "qq_task_preview" and "preview_image" in result:
                result = dict(result)
                preview = result.pop("preview_image")
                if arguments.get("operation") == "recover" and result.get("status") == "ok":
                    image_item = _task_preview_item(preview)
                if image_item is None:
                    result = {"status": "unavailable", "reason": "preview_invalid"}
                else:
                    result["preview_presented"] = True
                    result["next"] = "同一个工具结果已附图。读到图中细节后用 verify，无需再次恢复。"
            content_items = [{"type": "inputText", "text": json.dumps(result, ensure_ascii=False)}]
            if image_item is not None:
                content_items.append(image_item)
            self.write({"id": value["id"], "result": {
                "contentItems": content_items,
                "success": result.get("status") not in {"refused", "unavailable"}}})
            if image_item is not None and hasattr(self.actions, "preview_presented"):
                self.actions.preview_presented = True
            protocol_v2 = getattr(self.actions, "protocol", "1") == "2"
            if ((not protocol_v2 and name == "qq_reply" and result.get("status") in {"accepted", "unknown"}) or
                    (name == "qq_close_conversation" and result.get("status") == "silent")):
                # The actor outcome, not native turn completion, closes this
                # foreground interaction. Save it only after writing the tool
                # response so the model has received the actual result.
                self.action_closed = True
                self.action_outcome = result
            return
        if method in {"item/started", "item/completed"} and isinstance(params, dict):
            item = params.get("item", {})
            if item.get("type") == "dynamicToolCall":
                # Map metadata only; arguments and receipts stay out of progress.
                item = {"type": "mcpToolCall", "server": SERVER, "tool": item.get("tool")}
                value = {**value, "params": {**params, "item": item}}
            elif item.get("type") == "contextCompaction":
                value = {**value, "params": {**params, "item": {"type": "context_compaction"}}}
                if params.get("threadId") != self.thread_id or params.get("turnId") != self.turn_id:
                    raise common.SafeFailure("foreign_session")
                self.emit({"type": "item.started" if method.endswith("started") else "item.completed",
                           "item": {"type": "context_compaction"}})
                return
        return super().notification(value)


def _native_tool_definitions(actions):
    from companion_actor_tools import tool_definitions
    # Python children can load newer source before the long-lived JS worker rotates.
    tools = tool_definitions(
        getattr(actions, "protocol", "1"),
        structured_sticker=os.environ.get("COMPANION_STRUCTURED_STICKER") == "1",
        sticker_lookup=os.environ.get("COMPANION_STICKER_LOOKUP") == "1",
        sticker_collection=os.environ.get("COMPANION_STICKER_COLLECTION") == "1",
        task_preview=getattr(actions, "task_preview", False) is True,
        action_status=getattr(actions, "action_status_enabled", False) is True,
        attachment_lookup=os.environ.get("COMPANION_ATTACHMENT_LOOKUP") == "1",
    )
    # Host opt-in only; the bound JS action remains the authority for eligibility.
    if getattr(actions, "ordinary_group_reply_without_decision", False) is True:
        for tool in tools:
            if tool["name"] == "qq_reply":
                tool["description"] = (
                    "向当前绑定群聊回复。message是实际要说的话；decision可省略，"
                    "如提供仍按当前brain_context校验。发送是否受理以实际工具回执为准。"
                )
    if hasattr(actions, "sticker_lookup_active"):
        actions.sticker_lookup_active = any(tool["name"] == "qq_find_stickers" for tool in tools)
    return tools


def _turn_input(prompt, input_items=None, *, verified_task_image=None):
    if not isinstance(prompt, str):
        raise common.SafeFailure("input_invalid")
    result = [{"type": "text", "text": prompt}]
    if input_items is None:
        return result
    if not isinstance(input_items, list) or len(input_items) > 6:
        raise common.SafeFailure("input_invalid")
    total = 0
    for item in input_items:
        if not isinstance(item, dict) or set(item) != {"type", "path"} or item.get("type") != "localImage":
            raise common.SafeFailure("input_invalid")
        path_text = item.get("path")
        if not isinstance(path_text, str) or not path_text:
            raise common.SafeFailure("input_invalid")
        try:
            path = Path(path_text)
            if not path.is_absolute() or path.is_symlink() or path.resolve(strict=True) != path:
                raise ValueError()
            info = path.stat()
            limit = MAX_TASK_RESULT_IMAGE_BYTES if path_text == verified_task_image else MAX_IMAGE_BYTES
            total += info.st_size
            if not path.is_file() or not 0 < info.st_size <= limit or total > MAX_TOTAL_IMAGE_BYTES:
                raise ValueError()
            # Reject reparse points along the path after the validated manifest boundary.
            current = Path(path.anchor)
            for part in path.parts[1:]:
                current = current / part
                attrs = getattr(current.lstat(), "st_file_attributes", 0)
                if current.is_symlink() or attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                    raise ValueError()
        except Exception as exc:
            raise common.SafeFailure("media_input_invalid") from exc
        result.append({"type": "localImage", "path": str(path)})
    return result


def register_task_preview_transport(native_actions, binding, turn_id, turn_start_params, expected_path):
    """Shared post-ack registration used by production and isolated native fixtures."""
    if (native_actions is None or not isinstance(binding, dict) or not binding
            or not isinstance(turn_id, str) or not turn_id
            or not isinstance(turn_start_params, dict) or not isinstance(expected_path, str)
            or not expected_path):
        return False
    items = turn_start_params.get("input")
    if not isinstance(items, list):
        return False
    matches = [item for item in items if isinstance(item, dict) and item.get("type") == "localImage"
               and item.get("path") == expected_path]
    if len(matches) != 1:
        return False
    register = getattr(native_actions, "register_preview_transport", None)
    if not callable(register):
        return False
    try:
        return register(binding, turn_id) is True
    except Exception:
        return False


def run_shared(proc, *, thread_id, cwd, model, effort, prompt, timeout,
               sink, native_actions, before_turn, on_context_window=None, expected_model_provider="openai",
               before_cleanup=None, input_items=None, source_label="QQ",
               task_preview_binding=None, task_preview_input_path=None, model_cache_path=None):
    """Preparation path: create once or resume an original-ledger binding.

    Closing proc closes only the stdio socket bridge. No shared-host restart,
    new thread, retry or default-host configuration write is performed here.
    """
    if ((thread_id is not None and not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", thread_id)) or
            native_actions is None or not callable(before_turn)
            or not isinstance(source_label, str) or source_label not in THREAD_SOURCE_LABELS):
        raise common.SafeFailure("config_invalid")
    created_thread = thread_id is None
    started_at = time.monotonic()
    client = NativeActionClient(proc, time.monotonic() + timeout, sink, native_actions,
                                task_preview_binding=task_preview_binding,
                                task_preview_input_path=task_preview_input_path)
    client.on_context_window = on_context_window
    failure = None
    cleanup_outcome = "not_needed"
    cleanup_category = "none"
    cleanup_terminal = "none"
    try:
        client.request("initialize", {"clientInfo": {"name": "companion-character-runtime", "version": "0.1.0"},
                                      "capabilities": {"experimentalApi": True}})
        client.write({"method": "initialized"})
        servers = effective_servers(client.request("config/read", {"includeLayers": False}).get("config", {}))
        params = {"cwd": str(cwd), "model": model, "approvalPolicy": "never",
                  "sandbox": "read-only", "config": shared_thread_config(
                      servers, expected_model_provider, model=model, cache_path=model_cache_path)}
        if thread_id is None:
            params.update(ephemeral=False, dynamicTools=_native_tool_definitions(native_actions))
            response = client.request("thread/start", params)
        else:
            params.update(threadId=thread_id, excludeTurns=True)
            response = client.request("thread/resume", params)
        resumed = response["thread"]
        if thread_id is not None and resumed.get('status',{}).get('type')!='idle':
            raise common.SafeFailure('native_resume_unavailable')
        if ((thread_id is not None and resumed.get("id") != thread_id) or resumed.get("ephemeral") is not False
                or not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", resumed.get("id", ""))):
            raise common.SafeFailure("config_invalid")
        # Bind the same provider as the dedicated original character runner.
        if response.get("modelProvider") != expected_model_provider:
            raise common.SafeFailure("config_invalid")
        thread_id = resumed["id"]
        client.thread_id = thread_id
        if not client.emitted_thread:
            client.emit({"type": "thread.started", "thread_id": thread_id})
            client.emitted_thread = True
        # This callback must read back the original durable task/thread binding.
        # A progress event or successful socket handshake is not sufficient.
        if before_turn(thread_id) is not True:
            raise common.SafeFailure("config_invalid")
        if created_thread:
            # thread/start has no title field in the native schema. Use the
            # explicit naming API only for new threads; same-source resume
            # must keep its existing native thread unchanged.
            name = f"{source_label}执行｜{thread_id[-6:]}｜{time.strftime('%m%d-%H%M')}"
            prior_deadline = client.deadline
            try:
                client.deadline = min(prior_deadline, time.monotonic() + 2.0)
                client.request("thread/name/set", {"threadId": thread_id, "name": name})
            except Exception as exc:
                category = getattr(exc, "category", "transport_error")
                if not isinstance(category, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", category):
                    category = "transport_error"
                logging.getLogger(__name__).warning(
                    "native_thread_name_set_failed source=%s thread_suffix=%s category=%s",
                    source_label, thread_id[-6:], category)
            finally:
                client.deadline = prior_deadline
        turn_start = client.request("turn/start", {"threadId": thread_id, "model": model, "effort": effort,
                                                    "input": _turn_input(prompt, input_items,
                                                                         verified_task_image=task_preview_input_path if task_preview_binding else None)})
        response_turn_id = _turn_start_id(turn_start)
        confirmed_turn_id = getattr(client, "confirmed_turn_id", None)
        if isinstance(confirmed_turn_id, str) and confirmed_turn_id != response_turn_id:
            raise common.SafeFailure("cli_protocol_invalid")
        client.confirmed_turn_id = response_turn_id
        client.turn_id = response_turn_id
        while not client.completed and not client.action_closed:
            client.notification(client.next())
        if client.action_closed:
            return client.collector.reply or ""
        return client.collector.reply or ""
    except BaseException as exc:
        failure = exc
        raise
    finally:
        # Interrupt only the turn this client actually observed, and only while
        # the original durable source binding still points at this thread.
        # This uses a separate, short deadline and never replaces the original
        # failure (including its protocol phase).
        if ((failure is not None or client.action_closed) and client.thread_id
                and isinstance(client.confirmed_turn_id, str) and client.confirmed_turn_id
                and not client.completed):
            try:
                if (before_cleanup or before_turn)(client.thread_id) is True:
                    cleanup_outcome = "attempted"
                    prior_deadline = client.deadline
                    try:
                        client.deadline = time.monotonic() + 2.0
                        client.request("turn/interrupt", {
                            "threadId": client.thread_id, "turnId": client.confirmed_turn_id})
                        # Acceptance of interrupt is not proof that the native
                        # writer has finished. Drain only this turn, within the
                        # same cleanup budget, before the next scene may resume.
                        while not client.completed and time.monotonic() < client.deadline:
                            event = client.next()
                            if event.get("method") == "turn/completed":
                                params = event.get("params", {})
                                if (params.get("threadId") != client.thread_id
                                        or params.get("turn", {}).get("id") != client.confirmed_turn_id):
                                    raise common.SafeFailure("foreign_session")
                                terminal_status = params["turn"].get("status")
                                if terminal_status in {"interrupted", "failed"}:
                                    cleanup_terminal = terminal_status
                                    cleanup_outcome = "drained"
                                    break  # Real terminal observation, not a successful turn.
                            client.notification(event)
                        if client.completed:
                            cleanup_terminal = "completed"
                            cleanup_outcome = "drained"
                        elif cleanup_terminal == "none":
                            cleanup_outcome = "timeout"
                            cleanup_category = "timeout"
                    finally:
                        client.deadline = prior_deadline
                else:
                    cleanup_outcome = "binding_skipped"
            except BaseException as cleanup_error:
                cleanup_outcome = "error"
                category = getattr(cleanup_error, "category", None)
                if isinstance(category, str) and category in common.SAFE_FAILURE_CATEGORIES:
                    cleanup_category = category
                else:
                    cleanup_category = "transport_error"
                if getattr(cleanup_error, "category", None) == "timeout":
                    cleanup_outcome = "timeout"
        observed_terminal = getattr(client, "terminal_kind", "none")
        if observed_terminal not in {"none", "completed", "non_completed", "error"}:
            observed_terminal = "unknown"
        if client.action_closed and observed_terminal == "none":
            terminal_kind = "action_closed"
        else:
            terminal_kind = observed_terminal
        category = getattr(failure, "category", "none") if failure is not None else "none"
        if not isinstance(category, str) or category not in common.SAFE_FAILURE_CATEGORIES:
            category = "internal_error" if failure is not None else "none"
        phase = getattr(failure, "phase", None) if failure is not None else None
        safe_phases = {"initialize", "config/read", "thread/start", "thread/resume",
                       "turn/start", "turn/wait", "turn/event", "turn/completed"}
        if phase not in safe_phases:
            phase = ("turn/completed" if terminal_kind == "completed" else
                     "turn/wait" if category == "timeout" else "turn/event")
        if category == "timeout":
            terminal_kind = "timeout"
        duration_ms = max(0, int((time.monotonic() - started_at) * 1000))
        trace = {"type": "execution.transport_trace", "phase": phase, "category": category,
                 "terminal": terminal_kind, "duration_ms": duration_ms,
                 "cleanup": cleanup_outcome, "cleanup_category": cleanup_category,
                 "cleanup_terminal": cleanup_terminal}
        if sink is not None:
            try:
                sink(trace)
            except Exception:
                # Diagnostics must never replace the turn result or failure.
                pass
        logger = logging.getLogger(__name__)
        log = logger.warning if failure is not None or cleanup_outcome in {"error", "timeout"} else logger.info
        log("native_turn_trace phase=%s category=%s terminal=%s duration_ms=%d cleanup=%s cleanup_category=%s cleanup_terminal=%s",
            phase, category, terminal_kind, duration_ms, cleanup_outcome, cleanup_category, cleanup_terminal)
        try: proc.stdin.close()
        except Exception: pass
        try: proc.wait(timeout=2)
        except Exception: common._terminate_child(proc)


def run(proc, *, argv, cwd, env, launch, model, effort, prompt, timeout, sink=None, on_process=None,
        native_actions=None, input_items=None, task_preview_binding=None, task_preview_input_path=None):
    deadline = time.monotonic() + timeout
    current = proc
    try:
        # Same preflight pattern as the existing native image runner: inspect,
        # disable inherited MCP leaves once, and verify before creating a turn.
        for attempt in range(2):
            client = (NativeActionClient(current, deadline, sink, native_actions,
                                         task_preview_binding=task_preview_binding,
                                         task_preview_input_path=task_preview_input_path)
                      if native_actions is not None else Client(current, deadline, sink))
            client.request("initialize", {"clientInfo": {"name": "companion-character-runtime", "version": "0.1.0"}, "capabilities": {"experimentalApi": True}})
            client.write({"method": "initialized"})
            servers = effective_servers(client.request("config/read", {"includeLayers": False}).get("config", {}))
            unwanted = [name for name, item in servers.items() if item["enabled"] and (native_actions is not None or name != SERVER)]
            if native_actions is None and (SERVER not in servers or servers[SERVER]["enabled"] is not True):
                raise common.SafeFailure("config_invalid")
            if not unwanted: break
            if attempt: raise common.SafeFailure("unexpected_capability")
            current.stdin.close()
            try: current.wait(timeout=2)
            except Exception: common._terminate_child(current)
            for name in unwanted: argv.extend(["--config", "mcp_servers." + name + ".enabled=false"])
            current = launch(argv, cwd, env)
            if on_process: on_process(getattr(current, "pid", None))
        params = {"cwd": str(cwd), "model": model, "ephemeral": True,
                  "approvalPolicy": "never", "sandbox": "read-only"}
        if native_actions is not None:
            params["dynamicTools"] = _native_tool_definitions(native_actions)
        thread = client.request("thread/start", params)["thread"]
        if thread.get("ephemeral") is not True: raise common.SafeFailure("config_invalid")
        client.thread_id = thread["id"]
        if native_actions is None:
            status = client.request("mcpServerStatus/list", {"threadId": thread["id"], "serverName": SERVER, "detail": "full", "limit": 10})
            entries = status.get("data", [])
            if (len(entries) != 1 or entries[0].get("name") != SERVER or entries[0].get("runtimeStatus") != "connected"
                    or set(entries[0].get("tools", {})) != TOOL_NAMES): raise common.SafeFailure("unexpected_capability")
        client.request("turn/start", {"threadId": thread["id"], "model": model, "effort": effort,
                                      "input": _turn_input(prompt, input_items,
                                                           verified_task_image=task_preview_input_path if task_preview_binding else None)})
        while not client.completed: client.notification(client.next())
        return client.collector.reply or ""
    finally:
        try: current.stdin.close()
        except Exception: pass
        try: current.wait(timeout=2)
        except Exception: common._terminate_child(current)
