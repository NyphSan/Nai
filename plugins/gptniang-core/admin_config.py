"""Owner Web configuration registry over the existing runtime files."""
from dataclasses import dataclass
from pathlib import Path
import hashlib
from contextlib import ExitStack, contextmanager
import json
import math
import os
import re
import tempfile
import threading
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bridge import CompanionBridge, ROUTE_RE


class ConfigError(ValueError):
    def __init__(self, error, status=400, field=None):
        super().__init__(error)
        self.status = status
        self.payload = {"error": error, **({"field": field} if field else {})}


@dataclass(frozen=True)
class Field:
    id: str
    area: str
    label: str
    file: str | None
    key: str
    kind: str
    default: object = None
    effect: str = "hot"
    bounds: tuple = ()
    choices: tuple = ()
    description: str = ""


def field(id, area, label, file, kind, default=None, *, key=None, effect="hot", bounds=(), choices=(), description=""):
    return Field(id, area, label, file, key or id, kind, default, effect, bounds, choices, description)


TITLES = {"persona":"人格与形象", "mood":"心情与主动行为", "growth":"记忆与成长", "capabilities":"能力插件", "channels":"渠道与系统"}
EFFORT = (("low", "低"), ("medium", "中"), ("high", "高"))
AUDIENCE = ((1,"公开"),(4,"QQ 好友"),(16,"指定好友"),(64,"仅自己"),(128,"排除指定好友"))
MODEL_FIELDS = (
    field("model", "channels", "角色模型", "model-{kind}.json", "string", effect="read_only", description="由当前 Codex 能力验证及路由绑定固定。"),
    field("reasoning_effort", "channels", "推理强度", "model-{kind}.json", "select", effect="reload", choices=EFFORT),
    field("timeout_seconds", "channels", "模型超时（秒）", "model-{kind}.json", "integer", effect="reload", bounds=(1,120)),
    field("model_enabled", "channels", "模型路由配置", "model-{kind}.json", "boolean", key="enabled", effect="read_only", description="由原执行连接及渠道生命周期共同管理。"),
    field("execution_lifecycle", "channels", "执行聊天生命周期", "character-execution.json", "string", "shared", effect="read_only", description="由当前核验过的宿主描述和线程绑定决定。"),
)
OWNER_FIELDS = (
    field("daily_mood", "mood", "每日心情和骰点", "daily-mood.json", "boolean", False, key="enabled"),
    field("mood_cards", "mood", "默认心情卡", None, "string", "晴朗 8 分 / 45%，平常 6 分 / 40%，阴天 4 分 / 15%", effect="read_only"),
    field("mood_rules", "mood", "骰点与继承", None, "string", "每 10 分钟，D20；昨日心情 60%，新卡 40%；1 点 −1，20 点 +1.5", effect="read_only"),
    field("heartbeat_enabled", "mood", "允许主动行动", "config.json", "boolean", False, effect="reload"),
    field("runtime_enabled", "mood", "允许主动执行与发送", "config.json", "boolean", True, key="enabled", description="现有主人运行主动调度总开关。"),
    field("timezone", "mood", "主动发送时区", "config.json", "string", "Asia/Shanghai", description="IANA 时区。如 Asia/Shanghai。每日心情结算使用固定上海时区。"),
    field("quiet_start_hour", "mood", "每日安静时间开始", "config.json", "integer", 23, bounds=(0,23)),
    field("quiet_end_hour", "mood", "每日安静时间结束", "config.json", "integer", 9, bounds=(0,23)),
    field("daily_limit", "mood", "每日主动发送上限", "config.json", "integer", 4, bounds=(0,4)),
    field("autonomous_drawing", "mood", "允许奈自主绘画", "autonomous-drawing.json", "boolean", False, key="enabled"),
    field("qzone_enabled", "mood", "允许自主作品发 QQ 空间", "autonomous-drawing.json", "boolean", False, key="qzone.enabled"),
    field("qzone_visibility", "mood", "空间可见范围", "autonomous-drawing.json", "select", None, key="qzone.visibility", choices=AUDIENCE),
    field("qzone_target_uins", "mood", "指定或排除的 QQ 好友", "autonomous-drawing.json", "string-list", [], key="qzone.target_uins"),
    field("growth_enabled", "growth", "启用成长整理", "growth.json", "boolean", False, key="enabled"),
    field("silence_minutes", "growth", "话题静默收尾（分钟）", "growth.json", "integer", 20, bounds=(1,120)),
    field("conversation_mood_step", "growth", "每次对话心情变化", "growth.json", "number", .2, bounds=(0,1)),
    field("growth_rules", "growth", "整理和衰减", None, "string", "每周最多 20 条普通候选；15 天后降低召回权重；保护及承诺不衰减", effect="read_only"),
    field("bili_binding", "capabilities", "B 站账号绑定", "config.json", "secret", key="heartbeat_bili_auth_file", effect="read_only", description="账号凭据由 B 站官方授权流程管理。"),
)
PRIVATE_FIELDS = (
    field("drawing_enabled", "capabilities", "私聊绘画", "worker-private.json", "boolean", False, effect="reload"),
    field("drawing_authorization", "capabilities", "绘画许可记录", "qq-private.json", "secret", key="drawing_authorization_ref", effect="read_only", description="从此页开启绘画时记录你的许可。"),
    field("capture_style_feedback", "growth", "收集表达反馈", "worker-private.json", "boolean", False, effect="reload"),
    field("max_context_chars", "channels", "对话上下文字符预算", "config.json", "integer", 4200, bounds=(0,16000)),
    field("persona_core_context", "persona", "注入相关人格上下文", "config.json", "boolean", False, effect="reload"),
    field("transport_authorization", "channels", "QQ 桥授权材料", "qq-private.json", "secret", key="authorization", effect="read_only", description="由现有账号和桥接认证管理。"),
    field("visible_native_agent", "channels", "以可见执行聊天运行", "model-private.json", "boolean", False, effect="next_turn",
          description="旧模型入口标记。共享宿主的执行聊天由现有连接绑定管理。"),
)
GROUP_FIELDS = (
    field("group_mode", "channels", "群聊参与方式", "worker-group.json", "select", "quiet", key="mode", effect="reload", choices=(("quiet","安静"),("natural","自然参与"),("active","活跃"))),
    field("group_names", "channels", "群聊称呼", "worker-group.json", "string-list", [], key="names", effect="reload"),
    field("group_topic", "channels", "当前话题标识", "worker-group.json", "string", key="current_topic_id", effect="read_only", description="运行内部当前话题状态。"),
    field("group_cooldown", "channels", "群聊冷却（毫秒）", "worker-group.json", "integer", 0, key="cooldown_ms", effect="reload", bounds=(0,86400000)),
    field("group_batch", "channels", "自然消息合并窗口（毫秒）", "worker-group.json", "integer", 0, key="natural_batch_ms", effect="reload", bounds=(0,60000)),
    field("group_send", "channels", "允许群里发送", "qq-group.json", "boolean", False, key="send_enabled", effect="reload"),
    field("character_actions_enabled", "channels", "角色动作工具状态", "model-group.json", "boolean", False, effect="read_only",
          description="刊载当前工具协议开关。版本化执行与已绑定宿主管理此值。"),
    field("group_send_authorization", "channels", "群发送许可记录", "qq-group.json", "secret", key="authorization_ref", effect="read_only", description="从此页开启群发送时记录你的许可。"),
    field("drawing_enabled", "capabilities", "群聊绘画", "worker-group.json", "boolean", False, effect="reload"),
    field("drawing_authorization", "capabilities", "绘画许可记录", "qq-group.json", "secret", key="drawing_authorization_ref", effect="read_only", description="从此页开启绘画时记录你的许可。"),
)

LOCK = threading.RLock()


def read(path, *, optional=False):
    try:
        if path.is_symlink() or path.resolve() != path.absolute():
            raise OSError("unavailable store")
        if optional and not path.exists():
            return None
        if not path.is_file() or path.stat().st_size > 1_000_000:
            raise OSError("unavailable store")
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict):
            raise ValueError("store must be object")
        return data
    except (OSError, ValueError, UnicodeError) as error:
        raise ConfigError("config_store_unavailable", 503) from error


def atomic_write(path, data):
    encoded = (json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode()
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".nai-admin-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def value_of(data, name):
    for key in name.split("."):
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def assign(data, name, value):
    parent, _, key = name.rpartition(".")
    if parent:
        data = data.setdefault(parent,{})
    if value is None or name == "current_topic_id" and value == "":
        data.pop(key, None)
    else:
        data[key] = value


def validate(spec, value):
    match spec.kind:
        case "boolean": valid = type(value) is bool
        case "integer": valid = type(value) is int and spec.bounds[0] <= value <= spec.bounds[1]
        case "number": valid = type(value) in (int,float) and spec.bounds[0] <= value <= spec.bounds[1] and math.isfinite(value)
        case "select": valid = any(type(value) is type(option) and value == option for option,_ in spec.choices)
        case "string-list": valid = (isinstance(value,list) and len(value)<=50 and all(isinstance(item,str) and 0<len(item)<=120 and not re.search(r"[\x00-\x1f]",item) for item in value))
        case "string" | "secret": valid = isinstance(value,str) and len(value)<=512 and not re.search(r"[\x00-\x1f]",value) and (spec.kind!="secret" or bool(value.strip()))
        case _: valid = False
    if not valid:
        raise ConfigError("invalid_value", field=spec.id)
    if spec.id == "timezone":
        try: ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            if value != "Asia/Shanghai": raise ConfigError("invalid_timezone", field=spec.id)
    if spec.id == "qzone_target_uins" and any(not re.fullmatch(r"[1-9][0-9]{4,14}", item) for item in value):
        raise ConfigError("invalid_qq_numbers", field=spec.id)
    return value


def available_scopes(project, profile):
    try:
        marker=profile/".gptniang-test-profile"
        isolated=marker.is_file() and not marker.is_symlink() and marker.resolve()==marker
        bridge = CompanionBridge(project, profile, surface="owner", invoker=(lambda *_: None) if isolated else None)
    except ValueError as error:
        raise ConfigError("scope_binding_invalid",503) from error
    scopes = {}
    bases = [("owner", "主人私聊", profile)]
    private_dir = profile / "private-routes"
    if private_dir.is_dir() and not private_dir.is_symlink() and private_dir.resolve() == private_dir:
        bases += [(entry.name, "QQ 私聊", entry) for entry in sorted(private_dir.iterdir())
                  if re.fullmatch(r"private-[a-f0-9]{12}", entry.name) and entry.is_dir() and not entry.is_symlink()]
    for id, label, root in bases:
        route = read(root / "qq-private.json", optional=id != "owner")
        worker = read(root / "worker-private.json", optional=id != "owner")
        if not route or not worker:
            continue
        session, peer, bot = (route.get(key) for key in ("thread_id", "master_qq", "bot_qq"))
        if (not isinstance(session,str) or not session or session != worker.get("thread_id")
                or not all(isinstance(x,str) and re.fullmatch(r"[1-9][0-9]{0,15}",x) for x in (peer,bot))
                or id != "owner" and (session != f"qq-direct:{bot}:private:{peer}" or id != "private-"+hashlib.sha256(peer.encode()).hexdigest()[:12])):
            if id == "owner": raise ConfigError("scope_binding_invalid", 503)
            continue
        scopes[id] = {"id":id,"kind":"private","label":label if id=="owner" else f"私聊 {peer}","root":root,"session":session,"peer":peer,"bot":bot}
    routes = read(profile/"companion-routes.json", optional=True) or {}
    for item in routes.get("groups", []):
        id = item.get("key") if isinstance(item,dict) else None
        if not isinstance(id,str) or not ROUTE_RE.fullmatch(id) or id in scopes:
            continue
        try:
            binding=bridge._resolve_route(id,require_active=False)
        except (ValueError,OSError):
            continue
        if binding["runtime_root"].parent != profile/"group-routes":
            continue
        scopes[id]={"id":id,"kind":"group","label":f'群 {binding["config"]["group_id"]}',"root":binding["runtime_root"],"session":binding["session_id"],
                    "route_active":binding["enabled"] and not binding["paused"],"bot":binding["config"]["bot_id"]}
    return scopes


def scoped(project, profile, scope_id):
    if not isinstance(scope_id,str) or not ROUTE_RE.fullmatch(scope_id):
        raise ConfigError("scope_invalid")
    scopes=available_scopes(project,profile)
    if scope_id not in scopes:
        raise ConfigError("scope_not_found",404)
    return scopes, scopes[scope_id]


def field_path(profile, scope, spec):
    if not spec.file:
        return None
    root = profile if spec in OWNER_FIELDS or spec.file in {"character-execution.json","companion-routes.json"} else scope["root"]
    return root / spec.file.format(kind=scope["kind"])


def pending_path(scope):
    return scope["root"] / "admin-config-pending.json"


def spec_set(scope):
    return (*OWNER_FIELDS, *MODEL_FIELDS, *(PRIVATE_FIELDS if scope["kind"]=="private" else GROUP_FIELDS))


def editable(scope,spec):
    return (spec.effect!="read_only" and (spec not in OWNER_FIELDS or scope["id"]=="owner")
            and (scope["kind"]!="group" or scope.get("route_active") is True))


def snapshot(profile,scope):
    files = {file:read(file,optional=True) for file in {field_path(profile,scope,spec) for spec in spec_set(scope)}-{None}}
    pending = read(pending_path(scope),optional=True) or {}
    if pending and (pending.get("schema")!=1 or pending.get("scope")!=scope["id"] or pending.get("session")!=scope["session"]
                    or not isinstance(pending.get("changes"),dict) or not isinstance(pending.get("base"),dict)
                    or not isinstance(pending.get("awaiting_adoption",[]),list)):
        raise ConfigError("pending_config_unavailable",503)
    version=digest({"scope":scope["id"],"session":scope["session"],"files":{p.relative_to(profile).as_posix():data for p,data in files.items()},"pending":pending})
    return files,pending,version


def response(scopes,scope,files,pending,version,apply=None):
    parts={id:{"id":id,"title":title,"fields":[]} for id,title in TITLES.items()}
    for spec in spec_set(scope):
        file=field_path(scopes["owner"]["root"],scope,spec)
        effective=value_of(files.get(file),spec.key)
        effective=spec.default if effective is None else effective
        change=pending.get("changes",{}).get(spec.id,effective)
        can_edit=editable(scope,spec) and (file is None or files.get(file) is not None or spec.file in {"daily-mood.json","growth.json","autonomous-drawing.json"})
        row=dict(id=spec.id,label=spec.label,description=spec.description,type=spec.kind,value=change,default=spec.default,editable=can_edit,effect=spec.effect)
        if spec in OWNER_FIELDS and scope["id"]!="owner":
            row.update(inherited=True,description=f"{spec.description} 全局继承，只能在主人范围调整。".strip())
        if spec.bounds:
            row.update(min=spec.bounds[0],max=spec.bounds[1],step=1 if spec.kind=="integer" else "any")
        if spec.choices:
            row["choices"]=[dict(value=value,label=label) for value,label in spec.choices]
        if spec.kind=="secret":
            row.update(value=None, default=None, configured=isinstance(change,str) and bool(change.strip()))
        elif spec.id in pending.get("changes",{}):
            row["effective_value"]=effective
        parts[spec.area]["fields"].append(row)
    identify=lambda s:{k:s[k] for k in ("id","label","kind")}
    if apply is None:
        apply={"state":"pending" if pending else "current","available":bool(pending.get("changes"))}
        if pending.get("awaiting_adoption"):
            apply["reason"]="saved_receiver_not_ready"
    return {"schema":"nai-admin-config-v1","scope":identify(scope),"scopes":[identify(item) for item in scopes.values()],
            "sections":list(parts.values()),"revision":version,
            "apply":{**apply,"pending_fields":list(pending.get("changes",{}) or pending.get("awaiting_adoption",[]))}}


def updates(profile,scope,files,changes):
    specs={spec.id:spec for spec in spec_set(scope)}
    replacements={}
    for id,value in changes.items():
        spec=specs.get(id)
        if spec is None or not editable(scope,spec):
            raise ConfigError("field_read_only",400,id)
        file=field_path(profile,scope,spec)
        current=files.get(file)
        if current is None and spec.file not in {"daily-mood.json","growth.json","autonomous-drawing.json"}:
            raise ConfigError("config_store_unavailable",409,id)
        data=replacements.setdefault(file,json.loads(json.dumps(current or {})))
        if spec.key.startswith("qzone.") and not isinstance(data.get("qzone",{}),dict):
            raise ConfigError("config_store_unavailable",409,id)
        assign(data,spec.key,validate(spec,value))
        if file.name=="autonomous-drawing.json":
            data.update(schema=1,bot_qq=scope["bot"],master_qq=scope["peer"])
        if spec.id=="drawing_enabled":
            if value:data["drawing_runner"]="codex-native-v1"
            else:data.pop("drawing_runner",None)
    merged={**files,**replacements}
    if (owner_config:=replacements.get(profile/"config.json")) is not None and not 0<=owner_config.get("quiet_end_hour",9)<owner_config.get("quiet_start_hour",23)<=23:
        raise ConfigError("invalid_quiet_window",field="quiet_end_hour")
    if (autonomous:=replacements.get(profile/"autonomous-drawing.json")) is not None:
        zone=autonomous.get("qzone",{})
        if zone.get("enabled") is True:
            if zone.get("visibility") not in {x[0] for x in AUDIENCE}:
                raise ConfigError("qzone_visibility_required",field="qzone_visibility")
            if zone["visibility"] in (16,128) and not zone.get("target_uins"):
                raise ConfigError("qzone_target_uins_required",field="qzone_target_uins")
            zone.setdefault("authorization_ref","owner-web-explicit-qzone")
    kind=scope["kind"]
    worker=merged.get(scope["root"]/f"worker-{kind}.json") or {}
    route=merged.get(scope["root"]/f"qq-{kind}.json") or {}
    if "drawing_enabled" in changes and worker.get("drawing_enabled") is True and not route.get("drawing_authorization_ref"):
        route_file=scope["root"]/f"qq-{kind}.json"
        route=replacements.setdefault(route_file,dict(route))
        route["drawing_authorization_ref"]="owner-web-explicit-drawing"
    if "group_send" in changes and route.get("send_enabled") and not route.get("authorization_ref"):
        route_file=scope["root"]/"qq-group.json"
        route=replacements.setdefault(route_file,dict(route))
        route["authorization_ref"]="owner-web-explicit-group-send"
    return {path:value for path,value in replacements.items() if value!=files.get(path)}


def base_digests(profile,files,paths):
    return {p.relative_to(profile).as_posix():digest(files.get(p)) for p in paths}


def check_base(profile,files,pending):
    paths={p for p in files if p.relative_to(profile).as_posix() in pending.get("base",{})}
    if base_digests(profile,files,paths)!=pending.get("base",{}):
        raise ConfigError("pending_base_conflict",409)


@contextmanager
def transaction_lock(project, profile, scope):
    from persona_adjustments import _runtime_module
    journal=_runtime_module(project,"companion_journal")
    with ExitStack() as stack:
        for root in sorted({profile,scope["root"]}):
            stack.enter_context(journal._root_lock(root))
        yield


def commit(files, replacements):
    changed=[]
    try:
        for path,data in replacements.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write(path,data)
            changed.append(path)
    except OSError as error:
        for path in reversed(changed):
            if files.get(path) is None: path.unlink(missing_ok=True)
            else: atomic_write(path,files[path])
        raise ConfigError("config_write_failed",503) from error


def config(project,profile,scope_id="owner",payload=None,*,apply_reload=None):
    with LOCK:
        scopes,scope=scoped(project,profile,scope_id)
        files,pending,version=snapshot(profile,scope)
        if payload is None:
            if pending.get("awaiting_adoption") and not pending.get("changes"):
                from admin_services import service_status
                status=service_status(project,profile,scope)
                if status.get("ready") is True:
                    # Report actual adoption. Keep GET read-only; a later save may supersede this receipt.
                    pending={}
            return response(scopes,scope,files,pending,version)
        if set(payload) not in ({"scope","revision"},{"scope","revision","changes"},{"scope","revision","discard"}) or payload.get("scope")!=scope_id:
            raise ConfigError("invalid_request")
        if type(payload.get("revision")) is not str or payload["revision"]!=version:
            raise ConfigError("version_conflict",409)
        pending_file=pending_path(scope)
        specs={spec.id:spec for spec in spec_set(scope)}
        if payload.get("discard") is True:
            with transaction_lock(project,profile,scope):
                if snapshot(profile,scope)[2]!=version: raise ConfigError("version_conflict",409)
                if pending.get("awaiting_adoption") and not pending.get("changes"):
                    raise ConfigError("already_saved",409)
                if pending.get("awaiting_adoption"):
                    atomic_write(pending_file,{**pending,"changes":{},"base":{}})
                else:
                    pending_file.unlink(missing_ok=True)
        elif "changes" in payload:
            changes=payload["changes"]
            if not isinstance(changes,dict) or len(changes)>len(specs) or "discard" in payload:
                raise ConfigError("invalid_request")
            if pending.get("changes"): check_base(profile,files,pending)
            desired={**pending.get("changes",{}),**changes}
            updates(profile,scope,files,desired)
            def differs(id,value):
                spec=specs[id]
                current=value_of(files.get(field_path(profile,scope,spec)),spec.key)
                return value!=(spec.default if current is None else current)
            desired={id:value for id,value in desired.items() if differs(id,value)}
            # Owner heartbeat fields share config.json. Do not change the live file while an edit in that file awaits reload.
            deferred_files={field_path(profile,scope,specs[id]) for id in desired if specs[id].effect=="reload"}
            if "drawing_enabled" in desired:
                deferred_files.update({scope["root"]/f"worker-{scope['kind']}.json",scope["root"]/f"qq-{scope['kind']}.json"})
            defer={id:value for id,value in desired.items() if field_path(profile,scope,specs[id]) in deferred_files}
            hot={id:value for id,value in desired.items() if id not in defer}
            hot_updates=updates(profile,scope,files,hot)
            effective={**files,**hot_updates}
            if defer:
                target_files=updates(profile,scope,effective,defer)
                draft={"schema":1,"scope":scope_id,"session":scope["session"],"changes":defer,"base":base_digests(profile,effective,target_files),
                       **({"awaiting_adoption":pending["awaiting_adoption"]} if pending.get("awaiting_adoption") else {})}
            else:
                draft={**pending,"changes":{},"base":{}} if pending.get("awaiting_adoption") else None
            with transaction_lock(project,profile,scope):
                if snapshot(profile,scope)[2]!=version: raise ConfigError("version_conflict",409)
                commit({**files,pending_file:pending or None},{**hot_updates,pending_file:draft} if draft is not None or pending else hot_updates)
        elif apply_reload is not None:
            if not pending.get("changes"):
                return response(scopes,scope,files,pending,version)
            check_base(profile,files,pending)
            def write():
                with transaction_lock(project,profile,scope):
                    current,draft,actual=snapshot(profile,scope)
                    if actual!=version: raise ConfigError("version_conflict",409)
                    following=updates(profile,scope,current,draft["changes"])
                    adoption={"schema":1,"scope":scope_id,"session":scope["session"],"changes":{},"base":{},
                              "awaiting_adoption":list(dict.fromkeys([*draft.get("awaiting_adoption",[]),*draft["changes"]]))}
                    commit({**current,pending_file:draft},{**following,pending_file:adoption})
            outcome=apply_reload(project,profile,scope,write)
            current,draft,actual=snapshot(profile,scope)
            if outcome.get("state")=="current" and draft.get("awaiting_adoption") and not draft.get("changes"):
                with transaction_lock(project,profile,scope):
                    if snapshot(profile,scope)[2]==actual:
                        pending_file.unlink(missing_ok=True)
                current,draft,actual=snapshot(profile,scope)
            if outcome.get("state")=="pending" and not draft.get("changes"):
                outcome={**outcome,"available":False}
            return response(scopes,scope,current,draft,actual,outcome)
        else:
            raise ConfigError("invalid_request")
        current,draft,actual=snapshot(profile,scope)
        return response(scopes,scope,current,draft,actual)
