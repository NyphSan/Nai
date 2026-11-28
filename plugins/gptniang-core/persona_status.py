"""Read-only, evidence-bounded status projection for the persona home page."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
import re
from concurrent.futures import Future, ThreadPoolExecutor, wait
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any

try:  # Support both plugin package imports and the existing local-script style.
    from .bridge import CompanionBridge, PROJECT_ROOT, PROFILE_ROOT
except ImportError:  # pragma: no cover - exercised by the plugin's unittest invocation
    from bridge import CompanionBridge, PROJECT_ROOT, PROFILE_ROOT


_CACHE_SECONDS = 5.0
_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_MAX_GROUP_PROBES = 6
_GROUP_WAIT_SECONDS = 3.5
_GROUP_PROBE_CACHE_SECONDS = 15.0
_GROUP_EXECUTOR = ThreadPoolExecutor(max_workers=_MAX_GROUP_PROBES, thread_name_prefix="nai-status")
_GROUP_PROBES: dict[tuple[str, str], tuple[float, Future]] = {}
_GROUP_PROBE_LOCK = threading.RLock()
_SERVICE_CONFIG = PROJECT_ROOT / "outputs" / "2026-10-31-tulpa-removal" / "desktop-connection.prepare.json"
_SERVICE_CLI = PROJECT_ROOT / "tools" / "companion-runtime" / "desktop-transport" / "service_cli.mjs"


def _exploration_fields(project_root, profile_root, observed_at=None):
    if Path(project_root).resolve() != PROJECT_ROOT.resolve() or Path(profile_root).resolve() != PROFILE_ROOT.resolve():
        return {}
    runtime = str(PROJECT_ROOT / "tools" / "companion-runtime")
    if runtime not in sys.path:
        sys.path.append(runtime)
    try:
        from companion_exploration import latest_exploration_feeling, read_bound_interest, read_exploration_mood
    except (ImportError, OSError, ValueError, KeyError, TypeError):
        return {}
    fields = {}
    try:
        state, record = read_bound_interest(profile_root)
    except (OSError, ValueError, KeyError, TypeError):
        state = None
    if state:
        source = state["source"]
        status = state["status"]
        interest = _field(status, "已放下" if status == "retired" else state["interest"],
                          "探索经历 " + source["experience_id"], observed_at=observed_at)
        interest.update(revision=state.get("revision"), source_occurred_at=source.get("occurred_at"),
                        updated_at=state.get("updated_at"), revision_reason=state.get("revision_reason"))
        if isinstance(record, dict):
            candidates=record.get("owner_provided_candidates")
            if isinstance(candidates,list) and candidates:
                interest["owner_provided_candidates"]=candidates
            selected=record.get("selected_url")
            if isinstance(selected,str) and selected:
                interest["selected_url"]=selected
            choice_reason=record.get("choice_reason")
            if isinstance(choice_reason,str) and choice_reason:
                interest["choice_reason"]=choice_reason
            parts=[]
            if interest.get("owner_provided_candidates"):
                parts.append("主人提供的材料 "+ "、".join(interest["owner_provided_candidates"]))
            if interest.get("selected_url"):
                parts.append("奈当时选择 "+interest["selected_url"])
            if interest.get("choice_reason"):
                parts.append("当时的理由 "+interest["choice_reason"])
            if parts:
                interest["detail"]=" · ".join(parts)
        if state.get("decision_source"):
            interest["decision_experience_id"] = state["decision_source"]["experience_id"]
        fields["interest"] = interest
    recent = latest_exploration_feeling()
    if recent is not None:
        feeling = _field("recorded", "有历史记录", "探索经历 " + recent["id"],
                         observed_at=observed_at, detail=recent["feeling"])
        feeling["source_occurred_at"] = recent["_occurred_at"].isoformat()
        fields["last_feeling"] = feeling
    try:
        mood = read_exploration_mood(profile_root)
    except (OSError, ValueError, KeyError, TypeError):
        mood = None
    if mood and mood["current"]:
        current = mood["current"]
        source = current["source"]
        value = _field("recorded", current["mood_self_report"], "探索经历 " + source["experience_id"],
                       observed_at=observed_at, detail="奈当时的心情自述")
        value.update(revision=mood["revision"], source_occurred_at=source["occurred_at"],
                     valid_until=current["valid_until"])
        fields["mood"] = value
    return fields


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _field(state: str, label: str, source: str, *, observed_at: str | None = None,
           detail: str | None = None) -> dict[str, Any]:
    value: dict[str, Any] = {"state": state, "label": label, "source": source}
    if observed_at:
        value["observed_at"] = observed_at
    if detail:
        value["detail"] = detail
    return value


def _unknown(source: str, detail: str) -> dict[str, Any]:
    return _field("unknown", "未观测", source, detail=detail)


def _personal_runtime_field(profile_root: str | Path, observed_at: str) -> dict[str, Any]:
    """Project only the fixed local runtime descriptor; never infer it from QQ or desktop service."""
    source = "个人运行 descriptor + owner.lock + 本机进程存活检查"
    if Path(profile_root).resolve() != PROFILE_ROOT.resolve():
        return _unknown(source, "没有匹配的主人运行目录绑定。")
    base = Path(profile_root) / "persona-runtime"
    try:
        descriptor = _read_status_record(base / "descriptor.json", 16384)
        # This component is read after other status probes. Compare the tick to
        # its actual read time, not the start of the whole page projection.
        observed_at = _now()
        if descriptor.get("schema") != "nai-personal-runtime-v1":
            raise ValueError("runtime_schema")
        try:
            owner = _read_status_record(base / "owner.lock", 4096)
        except FileNotFoundError:
            terminal = descriptor.get("state")
            if terminal == "stopped" and descriptor.get("reason") == "managed_stop":
                stop = _read_status_record(base / "stop-request.json", 4096)
                if (stop.get("schema") == "nai-personal-runtime-stop-v1"
                        and isinstance(stop.get("request_id"), str)
                        and isinstance(stop.get("requested_at"), str)):
                    _time(stop["requested_at"])
                    return _field("stopped", "已停止", source, observed_at=observed_at,
                                  detail="运行器记录了受控停止并释放 owner 锁。")
            if terminal == "failed":
                result = _field("failed", "运行器已退出", source, observed_at=observed_at,
                                detail="运行器记录了失败终态；未运行。")
                for key in ("reason", "last_result"):
                    value = descriptor.get(key)
                    if isinstance(value, str):
                        result[key] = value
                return result
            return _field("unknown", "无法确认运行状态", source, observed_at=observed_at,
                          detail="没有运行锁，且缺少与终态匹配的受控停止记录。")
        pid, token = descriptor.get("pid"), descriptor.get("owner_token")
        if type(pid) is not int or pid <= 0 or not isinstance(token, str) or not token:
            raise ValueError("runtime_identity")
        if owner.get("pid") != pid or owner.get("owner_token") != token:
            return _field("stale", "运行身份已变化", source, observed_at=observed_at,
                          detail="描述符与 owner.lock 不匹配。")
        # The identity query below also proves existence. Never use os.kill(pid, 0)
        # as a Windows read probe: unsupported signals can terminate a process.
        started = descriptor.get("process_started_at")
        if not isinstance(started, str) or not _runtime_process_matches(pid, started):
            return _field("stale", "运行进程身份不匹配", source, observed_at=observed_at,
                          detail="PID 对应的系统进程创建时间与运行描述符不一致。")
        tick = descriptor.get("last_tick_at")
        operation = descriptor.get("current_operation")
        tick_age = None
        if isinstance(tick, str):
            tick_age = (_time(observed_at) - _time(tick)).total_seconds()
        if tick_age is not None and tick_age < -1:
            return _field("stale", "运行心跳时间异常", source, observed_at=observed_at,
                          detail="记录的心跳超前于实际读取时间，暂不能核实其新鲜度。")
        if tick_age is None or tick_age > 120:
            return _field("stale", "运行心跳已过期", source, observed_at=observed_at,
                          detail="进程虽存活，但未取得两分钟内的循环心跳。")
        label = "正在执行内部工作" if operation else "独立心跳运行中"
        detail = str(operation) if operation else "进程身份、owner.lock 与近期循环心跳相符。"
        result = _field("running", label, source, observed_at=observed_at, detail=detail)
        for key in ("last_tick_at", "next_tick_at", "next_slot_at", "current_operation", "last_result", "reason"):
            value = descriptor.get(key)
            if isinstance(value, (str, int, float, bool)):
                result[key] = value
        structured = descriptor.get("last_result")
        if isinstance(structured, dict):
            result["last_result"] = {key: value for key, value in structured.items()
                                     if key in {"status", "kind", "execution_state", "send_state"}
                                     and isinstance(value, str) and re.fullmatch(r"[a-z_]{1,60}", value)}
        return result
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return _field("unknown", "尚未部署或无法核实", source,
                      detail="没有完整、可匹配的个人运行描述符与进程身份回执。")


def _last_personal_wake(profile_root: str | Path) -> dict[str, Any]:
    """Read one actual wake in the exact current owner scope; no cross-route fallback."""
    source = "同主人作用域的心情骰点、内务 FIFO 与执行记录"
    try:
        try:
            from .bridge import OWNER_SESSION
        except ImportError:
            from bridge import OWNER_SESSION
        root = Path(profile_root).absolute()
        if root.resolve() != PROFILE_ROOT.resolve():
            raise ValueError("owner_root")
        route = _read_status_record(root / "qq-private.json", 65536)
        worker = _read_status_record(root / "worker-private.json", 65536)
        if (route.get("thread_id") != OWNER_SESSION or worker.get("thread_id") != OWNER_SESSION
                or not all(re.fullmatch(r"[1-9]\d*", str(route.get(key, ""))) for key in ("master_qq", "bot_qq"))):
            raise ValueError("owner_binding")
        scope = f"private-internal:{OWNER_SESSION}:{route['master_qq']}:{route['bot_qq']}"
        def connect(file):
            if not file.is_file() or file.is_symlink() or file.resolve() != file:
                raise ValueError("wake_database")
            db = sqlite3.connect(file.as_uri() + "?mode=ro", uri=True, timeout=.25)
            db.row_factory = sqlite3.Row
            return db
        with closing(connect(root / "qq-worker-state" / "companion-events.sqlite")) as db:
            row = db.execute("""SELECT e.event_id,e.run_id,e.state,e.execution_state,e.send_state,
                      e.created_at,e.settled_at,d.dice_id,d.point,d.before_mood,d.after_mood
                FROM companion_event_fifo e JOIN companion_mood_dice d ON d.event_id=e.event_id
                WHERE e.scope=? AND e.kind='mood_wake' AND d.persona_id='nai'
                  AND e.event_id='mood-dice:'||d.dice_id
                ORDER BY e.created_at DESC,e.seq DESC LIMIT 1""", (scope,)).fetchone()
        if row is None:
            return {"state": "unrecorded", "label": "没有可核实的实际唤醒记录", "source": source}
        value = {key: row[key] for key in row.keys()}
        value.update(state="recorded", event_state=row["state"], source=source, occurred_at=row["created_at"],
                     role_choice="not_recorded", reading="unavailable", knowledge="unavailable")
        try:
            with closing(connect(root / "qq-worker-state" / "accepted-ledger.sqlite")) as db:
                role = db.execute("""SELECT status,delivery_status FROM visible_agent_runs
                    WHERE run_id=? AND task_ref=? AND source='qq_private' AND route='owner'""",
                                  (row["run_id"], "task." + row["dice_id"])).fetchone()
            if role is not None:
                value["role_status"], value["delivery_status"] = role
                if role["status"] == "silent" and role["delivery_status"] == "not_sent":
                    value["role_choice"] = "silent"
        except (OSError, ValueError, sqlite3.Error):
            pass
        # Reuse the canonical catalog's original scope/registration checks.
        try:
            runtime = str(PROJECT_ROOT / "tools" / "companion-runtime")
            if runtime not in sys.path:
                sys.path.append(runtime)
            import companion_learning_agenda as agenda
            learning_scope = {"personaId": "wakaba_mutsumi", "sessionId": OWNER_SESSION,
                              "kind": "private", "conversationId": str(route["master_qq"]), "botId": str(route["bot_qq"])}
            db, key, *_ = agenda._open(root, learning_scope, write=False)
            with closing(db):
                count = db.execute("SELECT COUNT(*) FROM companion_learning_agenda WHERE scope_key=? AND last_trigger_id=?",
                                   (key, row["event_id"])).fetchone()[0]
            value["associated_learning_records"] = count
            value["reading"] = "not_recorded" if count == 0 else "associated_records"
            value["knowledge"] = "not_recorded" if count == 0 else "not_verified"
        except Exception:
            pass
        return value
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return {"state": "unavailable", "label": "实际唤醒记录暂不可核实", "source": source}


def _runtime_process_matches(pid: int, process_started_at: str) -> bool:
    """Verify one PID's OS creation time and fixed runtime entry, without returning its command line."""
    expected = _time(process_started_at)
    if os.name == "nt":
        node = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
        if not node:
            return False
        script = ("$p=Get-CimInstance Win32_Process -Filter 'ProcessId=" + str(pid) + "';"
                  "if($null -eq $p){exit 2};"
                  "$o=[ordered]@{created=$p.CreationDate.ToUniversalTime().ToString('o');"
                  "runtime=($p.CommandLine -like '*companion_personal_runtime.mjs*')};"
                  "$o|ConvertTo-Json -Compress")
        try:
            result = subprocess.run([node, "-NoProfile", "-NonInteractive", "-Command", script],
                                    capture_output=True, text=True, timeout=2, check=False,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            value = json.loads(result.stdout) if result.returncode == 0 else {}
            created = _time(value["created"])
            return value.get("runtime") is True and abs((created - expected).total_seconds()) < 1.1
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            return False
    proc_stat = Path(f"/proc/{pid}/stat")
    try:
        fields = proc_stat.read_text(encoding="ascii").split()
        expected_epoch = expected.timestamp()
        boot = Path("/proc/stat").read_text(encoding="ascii")
        boot_line = next(line for line in boot.splitlines() if line.startswith("btime "))
        ticks = int(fields[21])
        clock_ticks = os.sysconf("SC_CLK_TCK")
        actual_epoch = int(boot_line.split()[1]) + ticks / clock_ticks
        return abs(actual_epoch - expected_epoch) < 1.1
    except (OSError, ValueError, IndexError, StopIteration, AttributeError):
        return False


def _item(item_id: str, label: str, field: dict[str, Any]) -> dict[str, Any]:
    """Keep the stable module label separate from its changing status text."""
    return {"id": item_id, "label": label, "status_label": field["label"],
            **{key: value for key, value in field.items() if key != "label"}}


def _create_bridge(project_root: str | Path, profile_root: str | Path) -> CompanionBridge:
    return CompanionBridge(project_root, profile_root, surface="owner")


def _probe_execution_entry(project_root: str | Path) -> dict[str, Any]:
    """Use the fixed read-only service CLI probe; never treat it as UI liveness."""
    if Path(project_root).resolve() != PROJECT_ROOT or not _SERVICE_CONFIG.is_file() or not _SERVICE_CLI.is_file():
        return {"status": "unknown"}
    node = shutil.which("node")
    if not node:
        return {"status": "unknown"}
    try:
        completed = subprocess.run(
            [node, str(_SERVICE_CLI), "status", str(_SERVICE_CONFIG)],
            cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=3, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        value = json.loads(completed.stdout) if completed.returncode == 0 else {}
        if (isinstance(value, dict) and value.get("status") == "ready"
                and value.get("host_alive") is True):
            return {"status": "ready", "host_alive": True}
        if isinstance(value, dict) and value.get("status") in {"stopping", "stopped"}:
            return {"status": value["status"], "host_alive": value.get("host_alive") is True}
    except Exception:
        pass
    return {"status": "unknown"}


def _private_channel(value: Any, observed_at: str) -> dict[str, Any]:
    source = "CompanionBridge owner gptniang_status(target=all).private"
    unknown = _unknown(source, "管理器没有返回可验证的私聊接收状态。")
    if not isinstance(value, dict) or value.get("command") != "status":
        return _item("qq-private", "QQ 私聊", unknown)

    config = value.get("config")
    receiver = value.get("receiver")
    if not isinstance(config, dict) or not isinstance(receiver, dict):
        return _item("qq-private", "QQ 私聊", unknown)
    if receiver.get("status") == "status_unavailable":
        field = _unknown(source, "私聊接收器状态读取失败；配置状态不代表运行就绪。")
    elif receiver.get("receiver_ready") is True:
        field = _field("ready", "接收器已报告就绪", source, observed_at=observed_at,
                       detail="这是 QQ 私聊接收状态，不代表 Codex 对话已连接。")
    elif receiver.get("receiver_ready") is False:
        field = _field("not_ready", "接收器未报告就绪", source, observed_at=observed_at,
                       detail="管理器当前未给出 ready 证明；不据此推断进程或账号故障。")
    else:
        field = _unknown(source, "接收器没有明确的 ready 状态。")
    return _item("qq-private", "QQ 私聊", field)


def _read_status_record(path: Path, max_bytes: int) -> dict:
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("status_record_path")
    with path.open("rb") as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("status_record_size")
    return json.loads(data)


def _time(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("status_record_time")
    return result


def _heartbeat_field(project_root, profile_root, private, observed_at):
    source = "主私聊接收器的心跳观测"
    if Path(project_root).resolve() != PROJECT_ROOT.resolve() or Path(profile_root).resolve() != PROFILE_ROOT.resolve():
        return None
    receiver = (private or {}).get("receiver") or {}
    pid = (receiver.get("child") or {}).get("pid")
    if receiver.get("receiver_ready") is not True or type(pid) is not int:
        return _unknown(source, "当前没有匹配且就绪的接收器。")
    try:
        path = Path(profile_root) / "qq-worker-state" / "heartbeat-observation.json"
        data = _read_status_record(path, 8192)
        if data.get("schema") != "nai-heartbeat-observation-v1" or data.get("pid") != pid:
            raise ValueError("heartbeat_worker_changed")
        observed = _time(data["observed_at"])
        checked = _time(observed_at)
        if not 0 <= (checked - observed).total_seconds() <= 180:
            raise ValueError("heartbeat_observation_stale")
        next_check = _time(data["next_check_at"]) if data.get("next_check_at") is not None else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return _unknown(source, "当前接收器还没有新鲜的心跳观测。")
    labels = {"quiet_hours": "安静时段", "inbound_pending": "还有消息待处理", "role_busy": "奈正在处理事情",
              "active_role_run": "角色回合进行中", "duplicate": "本时段已有机会", "paused": "已暂停",
              "disabled": "未启用", "queued": "机会已交给奈", "result_observed": "已有回合结果",
              "scheduler_fault": "调度出错", "recent_activity": "刚有过互动", "daily_limit": "今日次数已用完",
              "mood_waiting_rules": "等待今日规则", "mood_waiting_slot": "下一次骰点检查"}
    reason = data.get("reason")
    label = labels.get(reason, "等待下次检查") if isinstance(reason, str) else "等待下次检查"
    scheduled = next_check is not None and next_check > checked
    field = _field("scheduled" if scheduled else "unknown", label, source,
                   observed_at=data["observed_at"], detail="预计时间是接收器下次检查，不代表奈一定开口。")
    if scheduled:
        field["due_at"] = data["next_check_at"]
    if reason == "quiet_hours":
        try:
            if _time(data["eligible_after"]) > checked:
                field["eligible_after"] = data["eligible_after"]
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
    if isinstance(reason, str):
        field["last_check_reason"] = reason
    settings = data.get("effective_settings")
    if (isinstance(settings, dict) and isinstance(settings.get("version"), str)
            and re.fullmatch(r"[0-9a-f]{12}", settings["version"])
            and all(type(settings.get(key)) is int and 0 <= settings[key] <= 23
                    for key in ("quiet_start_hour", "quiet_end_hour"))
            and type(settings.get("daily_limit")) is int
            and isinstance(settings.get("timezone"), str)
            and type(settings.get("heartbeat_enabled")) is bool
            and isinstance(settings.get("observed_at"), str)):
        field["effective_settings"] = {key: settings[key] for key in
            ("version", "timezone", "quiet_start_hour", "quiet_end_hour", "daily_limit",
             "heartbeat_enabled", "observed_at")}
    event = data.get("event")
    if isinstance(event, dict) and isinstance(event.get("event_id"), str):
        try:
            from companion_opportunity_projection import project_heartbeat_opportunity

            projected = project_heartbeat_opportunity(
                event["event_id"], claim_attempts=[event],
                queue_attempts=[event] if event.get("queued") is True else [],
                role_receipts=[event["receipt"]] if "receipt" in event else [],
                scheduler={"next_check_at": data["next_check_at"]})
            field["last_opportunity"] = {key: projected[key] for key in ("event_id", "claim_state", "role_choice")}
        except (ImportError, ValueError, TypeError):
            pass
    return field


def _interruption_evidence(bridge: Any, route_key: str) -> dict | None:
    """Correlate the scoped receiver lifecycle and last role turn without returning content."""
    evidence = None
    try:
        binding = bridge._resolve_route(route_key, require_active=True)
        state = binding["runtime_root"] / "qq-group-worker-state"
        identity = _read_status_record(state / "identity.json", 8192)
        fingerprint = identity["identity"]
        group, session = binding["config"]["group_id"], binding["session_id"]
        if (not re.fullmatch(r"[a-f0-9]{64}", fingerprint) or identity.get("role") != "qq_group_worker"
                or identity.get("session_id") != session or identity.get("group_id") != group):
            return None
        lifecycle = _read_status_record(state / f"lifecycle-{fingerprint}.json", 8192)
        if (lifecycle.get("identity") != fingerprint or lifecycle.get("session_id") != session
                or lifecycle.get("group_id") != group or lifecycle.get("status") != "processing_failed"):
            return None
        ended = lifecycle["ended_at"]
        stopped = _time(ended)
        evidence = {"interruption": {"at": ended, "label": "QQ 接收器处理失败后退出", "source": "该群接收器生命周期"}}
        ledger = state / f"terminal-{fingerprint}.sqlite"
        if ledger.resolve(strict=True) != ledger or not ledger.is_file():
            return evidence
        with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            turn = db.execute("SELECT task_ref,run_id,status,delivery_status,updated_at FROM visible_agent_runs "
                              "WHERE source='qq_group' ORDER BY updated_at DESC LIMIT 1").fetchone()
            if not turn:
                return evidence
            task, run, status, delivery, updated = turn
            if (status != "silent" or delivery not in {"not_sent", "silent"} or _time(updated) >= stopped
                    or not re.fullmatch(r"[a-z0-9]{1,30}", task)):
                return evidence
            row = db.execute("SELECT job_json FROM terminal_events WHERE key=? AND length(job_json)<=262144", (task,)).fetchone()
        job = json.loads(row[0]) if row else _read_status_record(state / fingerprint / f"{task}.json", 262144)
        if (job.get("session_id") == session and job.get("group_id") == group and job.get("identity") == fingerprint
                and job.get("agent_run_id") == run and job.get("turn_closed") is True
                and any(action.get("kind") == "close" and action.get("status") == "silent"
                        for action in job.get("actor_actions", []) if isinstance(action, dict))):
            evidence["choice"] = {"at": updated, "label": "奈看过这轮消息，选择留白", "source": "角色回合及静默收尾记录"}
        return evidence
    except (OSError, ValueError, TypeError, AttributeError, KeyError, sqlite3.Error):
        return evidence


def _probe_group(bridge: Any, route_key: str) -> dict[str, Any]:
    """Fetch one route's safe runtime summary; never return identity/config data."""
    result: dict[str, Any] = {}
    try:
        result["runtime"] = bridge.call("gptniang_status", {"target": "group", "route": route_key})
    except Exception:
        result["runtime"] = None
    runtime = result["runtime"]
    worker = runtime.get("worker") if isinstance(runtime, dict) else None
    if isinstance(worker, dict) and worker.get("status") == "configured" and worker.get("last_safe_reason") == "processing_failed":
        result["evidence"] = _interruption_evidence(bridge, route_key)
    result["observed_at"] = _now()
    return result


def _group_future(bridge: Any, profile_root: str | Path, route_key: str) -> Future:
    key = (str(Path(profile_root).absolute()), route_key)
    now = time.monotonic()
    with _GROUP_PROBE_LOCK:
        existing = _GROUP_PROBES.get(key)
        if existing and (not existing[1].done() or now - existing[0] < _GROUP_PROBE_CACHE_SECONDS):
            return existing[1]
        future = _GROUP_EXECUTOR.submit(_probe_group, bridge, route_key)
        _GROUP_PROBES[key] = (now, future)
        def completed(done: Future, *, probe_key: tuple[str, str] = key) -> None:
            with _GROUP_PROBE_LOCK:
                current = _GROUP_PROBES.get(probe_key)
                if current and current[1] is done:
                    _GROUP_PROBES[probe_key] = (time.monotonic(), done)
        future.add_done_callback(completed)
        return future


def _group_channels(value: Any, observed_at: str, bridge: Any, profile_root: str | Path) -> list[dict[str, Any]]:
    source = "CompanionBridge owner gptniang_status(target=all).groups"
    if not isinstance(value, dict) or value.get("command") != "groups":
        return [_item("qq-group-1", "QQ 群", _unknown(source, "群路由摘要不可用。"))]
    groups = value.get("groups")
    if value.get("status") != "configured" or not isinstance(groups, list):
        return [_item("qq-group-1", "QQ 群", _unknown(source, "群路由配置摘要不可用。"))]
    if not groups:
        return [_item("qq-group-none", "QQ 群", _field(
            "not_configured", "未配置群路由", source, observed_at=observed_at))]

    result = []
    if len(groups) > _MAX_GROUP_PROBES:
        groups = groups[:_MAX_GROUP_PROBES]
    pending: list[tuple[int, dict[str, Any], str | None, Future | None]] = []
    for index, route in enumerate(groups, 1):
        if not isinstance(route, dict):
            item_id, label = f"qq-group-{index}", f"QQ 群 {index}"
            field = _unknown(source, "群路由条目格式不可用。")
        else:
            route_key = route.get("key")
            group_id = None
            if isinstance(route_key, str) and route_key and bridge is not None:
                try:
                    binding = bridge._resolve_route(route_key, require_active=False)
                    config = binding.get("config") if isinstance(binding, dict) else None
                    candidate_id = config.get("group_id") if isinstance(config, dict) else None
                    if isinstance(candidate_id, str) and candidate_id.isdigit() and len(candidate_id) <= 32:
                        group_id = candidate_id
                except Exception:
                    pass
            item_id, label = ((f"qq-group-{group_id}", f"QQ 群 {group_id}") if group_id
                              else (f"qq-group-{index}", f"QQ 群 {index}"))
            if route.get("state") == "disabled" or route.get("enabled") is False:
                field = _field("disabled", "路由已停用", source, observed_at=observed_at)
            elif route.get("state") == "paused" or route.get("paused") is True:
                field = _field("paused", "路由已暂停", source, observed_at=observed_at)
            elif route.get("state") == "configured" and route.get("enabled") is True and route.get("paused") is False:
                if not isinstance(route_key, str) or not route_key or bridge is None:
                    field = _unknown(source, "路由配置有效，但没有执行只读接收器探查。")
                else:
                    pending.append((index, route, group_id, _group_future(bridge, profile_root, route_key)))
                    continue
            else:
                field = _unknown(source, "群路由状态未能确认。")
        result.append({"_order": index, "_item": _item(item_id, label, field)})

    futures = [future for _, _, _, future in pending if future is not None]
    if futures:
        wait(futures, timeout=_GROUP_WAIT_SECONDS)
    for index, route, group_id, future in pending:
        route_result: dict[str, Any] = {}
        if future is not None and future.done():
            try:
                route_result = future.result()
            except Exception:
                route_result = {}
        if isinstance(group_id, str) and group_id.isdigit() and len(group_id) <= 32:
            item_id, label = f"qq-group-{group_id}", f"QQ 群 {group_id}"
        else:
            item_id, label = f"qq-group-{index}", f"QQ 群 {index}"
        probe_source = "CompanionBridge owner group-status 安全摘要"
        runtime = route_result.get("runtime")
        route_observed_at = route_result.get("observed_at") if isinstance(route_result.get("observed_at"), str) else observed_at
        worker = runtime.get("worker") if isinstance(runtime, dict) else None
        config = runtime.get("config") if isinstance(runtime, dict) else None
        safe_reason_labels = {
            "processing_failed": "最近处理失败",
            "intake_failed": "最近接收失败",
            "transport_unavailable": "传输入口不可用",
            "connection_lost": "连接中断",
        }
        reason_detail = safe_reason_labels.get(worker.get("last_safe_reason")) if isinstance(worker, dict) else None
        if not future or not future.done():
            field = _unknown(probe_source, "本群探查超过3.5秒总等待预算；其他群独立显示，后续刷新复用在途结果。")
        elif isinstance(config, dict) and config.get("valid") is False:
            field = _field("not_configured", "群接收配置无效", probe_source, observed_at=route_observed_at)
        elif isinstance(worker, dict) and all(worker.get(k) is True for k in
                                               ("authenticated", "process_verified", "lease_valid")):
            field = _field("ready", "群接收器已认证且租约有效", probe_source,
                           observed_at=route_observed_at,
                           detail="仅表示该 QQ 群接收器状态，不代表 Codex 会话已连接。")
        elif isinstance(worker, dict) and worker.get("status") == "configured":
            field = _field("not_running", "已配置，当前无接收器运行证明", probe_source,
                           observed_at=route_observed_at,
                           detail="进程认证、身份校验或租约至少一项未通过。"
                           + (f" {reason_detail}。" if reason_detail else ""))
        elif isinstance(worker, dict) and worker.get("status") in {"disabled", "paused", "stopped"}:
            state = worker["status"]
            field = _field(state, {"disabled": "群接收器已停用", "paused": "群接收器已暂停",
                                   "stopped": "群接收器已停止"}[state], probe_source, observed_at=route_observed_at)
        else:
            field = _unknown(probe_source, "本路由的只读接收器探查未返回可判定状态。")
        item = _item(item_id, label, field)
        if field["state"] == "not_running" and route_result.get("evidence"):
            item["evidence"] = route_result["evidence"]
        result.append({"_order": index, "_item": item})
    result.sort(key=lambda row: row["_order"])
    return [row["_item"] for row in result]


def _tool_fields(groups: Any) -> list[dict[str, Any]]:
    source = "项目内能力实现与当前授权状态"
    drawings = [item.get("drawing") for item in groups.get("groups", [])
                if isinstance(groups, dict) and isinstance(item, dict)
                and isinstance(item.get("drawing"), dict)] if isinstance(groups, dict) else []
    if any(item.get("state") == "configured" for item in drawings):
        drawing_config = _field("configured", "至少一个群有绘画配置", "CompanionBridge owner groups.drawing")
    elif drawings and all(item.get("state") == "disabled" for item in drawings):
        drawing_config = _field("disabled", "群绘画均已关闭", "CompanionBridge owner groups.drawing")
    else:
        drawing_config = _unknown("CompanionBridge owner groups.drawing", "群绘画配置未能确认。")
    no_current_auth = _field("unknown", "本次授权未观测", "当前请求/会话授权入口")
    return [
        _item("qq-chat", "QQ 对话", _field(
            "declared", "本地运行器支持；当前接收状态见渠道", source,
            detail="群接收器状态单独核实；私聊接收器与当前聊天授权不由配置推断。")),
        _item("emoji-collection", "表情收藏", _field(
            "unknown", "当前可用状态未观测", source,
            detail="历史实现/验收不等于当前入口和授权已就绪。")),
        {**_item("drawing", "绘画", drawing_config), "configuration": drawing_config,
         "authorization": no_current_auth},
        _item("web", "网页探索", _field(
            "unknown", "当前可用状态未观测", source,
            detail="历史验收不作为当前会话能力证明。")),
        _item("bilibili", "B 站探索", _field(
            "unknown", "当前可用状态未观测", source,
            detail="历史验收不作为当前会话能力证明。")),
    ]


def _daily_mood(profile_root, observed_at):
    root=Path(profile_root)
    try:
        flag=root/"daily-mood.json"
        if flag.is_symlink() or json.loads(flag.read_bytes()).get("enabled") is not True:return None
        database=root/"qq-worker-state"/"companion-events.sqlite"
        if not database.is_file() or database.resolve()!=database.absolute():return {"state":"awaiting_worker"}
        try: local=datetime.now(ZoneInfo("Asia/Shanghai"))
        except ZoneInfoNotFoundError:
            from datetime import timedelta
            local=datetime.now(timezone(timedelta(hours=8)))
        day=local.date().isoformat()
        with closing(sqlite3.connect(database.as_uri()+"?mode=ro",uri=True,timeout=0.25)) as db:
            db.row_factory=sqlite3.Row
            record=db.execute("""SELECT local_date,card_id,inherited_from,inherited_value,initial_mood,current_mood,version,updated_at,
                       rules_json,rules_status,rules_reason FROM companion_daily_mood WHERE persona_id='nai' AND local_date=?""",(day,)).fetchone()
            if record is None:return {"state":"awaiting_day","local_date":day}
            dice=db.execute("""SELECT d.point,d.outcome,d.before_mood,d.after_mood,d.created_at,e.state,e.send_state
                FROM companion_mood_dice d LEFT JOIN companion_event_fifo e ON e.event_id=d.event_id
                WHERE d.persona_id='nai' AND d.local_date=? ORDER BY d.created_at DESC LIMIT 1""",(day,)).fetchone()
            conversation=None
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='companion_mood_conversation'").fetchone():
                conversation=db.execute("""SELECT event_id,direction,before_mood,after_mood,settled_at
                    FROM companion_mood_conversation WHERE persona_id='nai' AND local_date=? ORDER BY settled_at DESC LIMIT 1""",(day,)).fetchone()
        return {**{k:record[k] for k in record.keys() if k!="rules_json"},"state":"ready","timezone":"Asia/Shanghai",
                "rules":json.loads(record["rules_json"]).get("points",[]),"last_dice":dict(dice) if dice else None,
                **({"last_conversation":dict(conversation)} if conversation else {}),
                "observed_at":observed_at}
    except FileNotFoundError:return None
    except (OSError,sqlite3.Error,ValueError,TypeError):return {"state":"unavailable"}


def _brain_last_outcome(project_root: str | Path, profile_root: str | Path) -> dict[str, Any]:
    """Owner panel only; exact bound scope, historical observation, never a live mood."""
    try:
        try:
            from .bridge import OWNER_SESSION
        except ImportError:
            from bridge import OWNER_SESSION
        profile = Path(profile_root).absolute()
        route = _read_status_record(profile / "qq-private.json", 65536)
        if route.get("thread_id") != OWNER_SESSION or not re.fullmatch(r"[1-9]\d*", str(route.get("master_qq", ""))):
            return {"state": "unavailable"}
        database = profile / "qq-worker-state" / "accepted-ledger.sqlite"
        if not database.is_file():
            return {"state": "unrecorded"}
        if database.resolve(strict=True) != database:
            return {"state": "unavailable"}
        runtime = str(Path(project_root) / "tools" / "companion-runtime")
        if runtime not in sys.path:
            sys.path.append(runtime)
        from companion_brain_state import latest_brain_outcome
        scope = {"channel": "private", "session_id": OWNER_SESSION,
                 "conversation_id": str(route["master_qq"])}
        with closing(sqlite3.connect(database.as_uri()+"?mode=ro", uri=True, timeout=0.2)) as conn:
            row = latest_brain_outcome(conn, scope)
        return {"state": "recorded" if row else "unrecorded", "scope": scope,
                "last_outcome": row, "meaning": "上一次已发生动作的简短判断，不代表当前正在思考或长期性格"}
    except (OSError, ValueError, TypeError, ImportError, sqlite3.Error):
        return {"state": "unavailable"}


def _build(project_root: str | Path, profile_root: str | Path) -> dict[str, Any]:
    observed_at = _now()
    try:
        bridge = _create_bridge(project_root, profile_root)
        manager = bridge.call("gptniang_status", {"target": "all"})
    except Exception:
        bridge = None
        manager = {"status": "unavailable"}

    manager_ok = isinstance(manager, dict) and manager.get("status") == "ok"
    private = manager.get("private") if manager_ok else None
    groups = manager.get("groups") if manager_ok else None
    channel_rows = [_private_channel(private, observed_at),
                    *_group_channels(groups, observed_at, bridge, profile_root)]

    entry = _probe_execution_entry(project_root)
    if entry.get("status") == "ready" and entry.get("host_alive") is True:
        connection = _field("ready", "奈的执行入口就绪", "固定 Desktop service_cli status", observed_at=observed_at,
                            detail="该证据只表示固定执行服务已就绪；不代表 Codex UI 或当前聊天已连接。")
    elif entry.get("status") in {"stopping", "stopped"}:
        connection = _field("not_ready", "奈的执行入口未就绪", "固定 Desktop service_cli status", observed_at=observed_at)
    else:
        connection = _unknown("固定 Desktop service_cli status", "未取得匹配固定实例的服务就绪回执。")

    persona_source = "当前状态没有权威人格状态记录"
    persona = {
        "mood": _field("unrecorded", "未记录", persona_source),
        "last_feeling": _field("unrecorded", "未记录", persona_source),
        "interest": _field("unrecorded", "未记录", persona_source),
        "next_wake": _field("unscheduled", "未排定", "没有已核实的主动调度记录"),
        **_exploration_fields(project_root, profile_root, observed_at),
    }
    runtime = _personal_runtime_field(profile_root, observed_at)
    persona["runtime"] = runtime
    persona["last_actual_wake"] = _last_personal_wake(profile_root)
    # The QQ worker observation remains a transport diagnostic, never the source
    # of the persona's own internal clock or possible wake slot.
    heartbeat = _heartbeat_field(project_root, profile_root, private, _now())
    if heartbeat is not None:
        for channel in channel_rows:
            if channel.get("id") == "qq-private":
                channel["heartbeat_diagnostic"] = heartbeat
                break
    if runtime.get("state") == "running":
        wake = _field("scheduled" if runtime.get("next_slot_at") else "unknown",
                      "内部巡检与可能唤醒", runtime.get("source", "个人运行 descriptor"),
                      observed_at=runtime.get("observed_at"),
                      detail="巡检是运行器计划；可能唤醒时段不保证一定触发。")
        if runtime.get("next_tick_at"):
            wake["next_tick_at"] = runtime["next_tick_at"]
        if runtime.get("next_slot_at"):
            wake["next_slot_at"] = runtime["next_slot_at"]
        elif runtime.get("reason") == "waiting_rules":
            wake["detail"] += " 今日规则仍在准备，尚无可核实的唤醒时段。"
        if runtime.get("reason") in {"heartbeat_disabled", "paused", "heartbeat_paused"}:
            paused = runtime["reason"] != "heartbeat_disabled"
            wake.update(state="paused" if paused else "disabled",
                        label="主动唤醒已暂停" if paused else "主动唤醒已关闭",
                        detail="内部巡检继续运行；当前设置不允许发起主动唤醒。")
            wake.pop("next_slot_at", None)
        persona["next_wake"] = wake
    daily = _daily_mood(profile_root, observed_at)
    if daily is not None:
        persona["daily_mood"] = daily
        if daily["state"]=="ready":
            score=daily["current_mood"]
            label="低落" if score<2 else "阴郁" if score<4 else "平静" if score<7 else "开心" if score<9 else "雀跃"
            persona["mood"]=_field("recorded",f"{label} · {score:.1f}/10","每日心情账本",observed_at=observed_at)
            persona["mood"]["updated_at"]=daily["updated_at"]
    return {
        "schema": "nai-persona-status-v1",
        "projection_revision": "nai-growth-state-g3",
        "experience_view": True,
        "observed_at": observed_at,
        "brain": {
            "connection": connection,
            "runtime": _personal_runtime_field(profile_root, observed_at),
            "activity": _unknown("Codex 当前回合运行证据", "不根据进程存在、配置或历史任务推断正在思考。"),
            "last_decision": _brain_last_outcome(project_root, profile_root),
        },
        "persona": persona,
        "channels": channel_rows,
        "tools": _tool_fields(groups),
    }


def build_persona_status(project_root: str | Path, profile_root: str | Path) -> dict[str, Any]:
    """Build a cached, redacted status projection from the existing owner bridge.

    Only the manager's bounded status summary and the bridge's local tool
    declarations are used. No messages, memories, credentials, or process list
    are read. A short cache prevents a page refresh burst from spawning repeated
    manager status calls.
    """
    key = (str(Path(project_root).absolute()), str(Path(profile_root).absolute()))
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached and now - cached[0] < _CACHE_SECONDS:
            return deepcopy(cached[1])
    value = _build(project_root, profile_root)
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic(), deepcopy(value))
        # Keep the process cache bounded even if fixtures call many roots.
        for stale_key, (created, _) in list(_CACHE.items()):
            if time.monotonic() - created >= _CACHE_SECONDS:
                _CACHE.pop(stale_key, None)
    return value
