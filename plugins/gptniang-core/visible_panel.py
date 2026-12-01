"""Loopback-only authenticated GPT娘 agent panel; never accepts paths or commands."""
from __future__ import annotations
import atexit, json, os, re, secrets, subprocess, sys, time, webbrowser, http.client, sqlite3, threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from urllib.request import Request, urlopen
from web_service_state import ADDRESS, PORT, SERVICE, TOKEN, descriptor_path, pack_token, unpack_token

PLUGIN = Path(__file__).resolve().parent
PROJECT = Path(r"C:\dev\Nai")
PROFILE = PROJECT / "outputs/2026-10-27-gpt-companion-roadmap/runtime-data"
DESCRIPTOR = descriptor_path()
PANEL_VERSION = "1.2.1"
MAX_BODY = 32768
COMPANION_ASSETS = {
    "assets/room-night-v2.svg": "image/svg+xml",
    "assets/room-day-v1.svg": "image/svg+xml",
    "assets/room-work-v1.svg": "image/svg+xml",
    "space.css": "text/css; charset=utf-8",
    "space.js": "text/javascript; charset=utf-8",
    "assets/room-night-v1.svg": "image/svg+xml",
    "styles.css": "text/css; charset=utf-8",
    "question.css": "text/css; charset=utf-8",
    "question.js": "text/javascript; charset=utf-8",
    "wake.js": "text/javascript; charset=utf-8",
    "wake.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "data.js": "text/javascript; charset=utf-8",
    "assets/bg-dream.svg": "image/svg+xml",
    "assets/nai-cutout.svg": "image/svg+xml",
    "assets/nai-curious-cut.svg": "image/svg+xml",
    "assets/nai-blink-cut.svg": "image/svg+xml",
}
_runtime = None
_group_runtimes = {}
_runtime_shutdown = False
_service_descriptor = None
_auth_lock = threading.Lock()
_pairings = {}
_sessions = {}
_password_attempts = []


def _issue(store, lifetime, limit):
    now=time.monotonic()
    for key, expiry in list(store.items()):
        if expiry<=now: del store[key]
    if len(store)>=limit: del store[next(iter(store))]
    token=secrets.token_urlsafe(32)
    store[token]=now+lifetime
    return token

def _runtime_instance(route=None):
    global _runtime
    if route is not None:
        if not isinstance(route,str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}",route): raise ValueError("route_invalid")
        from bridge import CompanionBridge
        bridge=CompanionBridge(PROJECT,PROFILE,surface="owner")
        bridge._resolve_route(route,require_active=True)
        if route not in _group_runtimes:
            sys.path.insert(0, str(PROJECT / "tools/companion-runtime"))
            from companion_visible_agent import AgentRuntime
            _group_runtimes[route]=AgentRuntime(PROJECT,PROFILE,surface="group",bound_route=route)
        return _group_runtimes[route],route
    if _runtime is None:
        sys.path.insert(0, str(PROJECT / "tools/companion-runtime"))
        from companion_visible_agent import AgentRuntime
        _runtime = AgentRuntime(PROJECT, PROFILE, surface="owner")
    return _runtime,None

def _alive(pid):
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            kernel32=ctypes.windll.kernel32
            kernel32.OpenProcess.restype=wintypes.HANDLE
            kernel32.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
            kernel32.GetExitCodeProcess.argtypes=[wintypes.HANDLE,ctypes.POINTER(wintypes.DWORD)]
            kernel32.GetExitCodeProcess.restype=wintypes.BOOL
            kernel32.CloseHandle.argtypes=[wintypes.HANDLE]
            kernel32.CloseHandle.restype=wintypes.BOOL
            handle=kernel32.OpenProcess(0x1000,False,int(pid))
            if not handle: return False
            exit_code=wintypes.DWORD()
            try:
                return bool(kernel32.GetExitCodeProcess(handle,ctypes.byref(exit_code)) and exit_code.value==259)
            finally:
                kernel32.CloseHandle(handle)
        except Exception: return False
    try: os.kill(int(pid), 0); return True
    except (OSError, ValueError, TypeError): return False

def _process_created(pid):
    try:
        import ctypes
        from ctypes import wintypes
        kernel32=ctypes.windll.kernel32
        kernel32.OpenProcess.restype=wintypes.HANDLE
        kernel32.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
        kernel32.GetProcessTimes.argtypes=[wintypes.HANDLE,ctypes.POINTER(wintypes.FILETIME),ctypes.POINTER(wintypes.FILETIME),ctypes.POINTER(wintypes.FILETIME),ctypes.POINTER(wintypes.FILETIME)]
        kernel32.GetProcessTimes.restype=wintypes.BOOL
        kernel32.CloseHandle.argtypes=[wintypes.HANDLE]
        kernel32.CloseHandle.restype=wintypes.BOOL
        handle=kernel32.OpenProcess(0x1000,False,int(pid))
        if not handle: return None
        creation=wintypes.FILETIME(); exit_time=wintypes.FILETIME(); kernel=wintypes.FILETIME(); user=wintypes.FILETIME()
        ok=kernel32.GetProcessTimes(handle,ctypes.byref(creation),ctypes.byref(exit_time),ctypes.byref(kernel),ctypes.byref(user))
        kernel32.CloseHandle(handle)
        if not ok: return None
        return (creation.dwHighDateTime<<32)|creation.dwLowDateTime
    except Exception: return None

def _descriptor_parent_ready():
    state=DESCRIPTOR.parent
    state.mkdir(exist_ok=True)
    st=state.lstat()
    if state.is_symlink() or not state.is_dir() or state.resolve(strict=True)!=state.absolute(): raise ValueError("descriptor_directory_invalid")

def _write_descriptor(value):
    _descriptor_parent_ready()
    if DESCRIPTOR.exists() and DESCRIPTOR.is_symlink(): raise ValueError("descriptor_symlink_refused")
    value=dict(value)
    if value.get("service")==SERVICE: value["credential"]=pack_token(value.pop("token"))
    temporary=DESCRIPTOR.with_name("visible-panel."+secrets.token_hex(8)+".tmp")
    fd=os.open(temporary,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    try:
        with os.fdopen(fd,"w",encoding="utf-8") as stream:
            json.dump(value,stream,separators=(",",":")); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary,DESCRIPTOR)
    finally:
        try: temporary.unlink()
        except OSError: pass

def _wait_panel_ready(timeout=4):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        descriptor=_read_descriptor()
        if descriptor:
            try:
                health=_panel_http(descriptor,"GET","/api/health")
                if health and health.get("version")==PANEL_VERSION: return descriptor
            except Exception: pass
        time.sleep(0.1)
    return None

def _read_descriptor():
    try:
        if DESCRIPTOR.parent.resolve(strict=True)!=DESCRIPTOR.parent.absolute(): return None
        st=DESCRIPTOR.lstat()
        if DESCRIPTOR.is_symlink() or st.st_size > 4096: return None
        d=json.loads(DESCRIPTOR.read_text(encoding="utf-8"))
        if isinstance(d,dict) and d.get("service")==SERVICE:
            if "token" in d: return None
            d["token"]=unpack_token(d.pop("credential"))
        if (not isinstance(d,dict) or d.get("version")!=PANEL_VERSION
                or type(d.get("pid")) is not int or type(d.get("created_at")) is not int
                or not isinstance(d.get("token"),str) or len(d["token"])<32): return None
        if d.get("pid")==-1 and time.time()-float(d.get("created_at",0))>15: return None
        if d.get("pid") not in (None,-1,os.getpid()) and not _alive(d.get("pid")): return None
        if type(d.get("port")) is not int or not 1 <= d["port"] <= 65535 or not isinstance(d.get("token"),str): return None
        expected=d.get("process_created")
        if d.get("pid") not in (-1,None) and expected is None: return None
        actual=_process_created(d.get("pid")) if d.get("pid") not in (None,-1) else None
        if expected is not None and actual!=expected: return None
        return d
    except Exception: return None


def _listener_descriptor():
    return _service_descriptor or _read_descriptor()

def _safe_runs(route=None, limit=50):
    rt,scope=_runtime_instance(route)
    runs=rt.list_runs(route=scope, limit=min(max(int(limit),1),50))
    if isinstance(runs,dict): runs=runs.get("runs",[])
    return [_public_run(x) for x in runs if isinstance(x,dict)][:50] if isinstance(runs,list) else []

def _public_activity(row, scope_name):
    if not isinstance(row,dict): return None
    value={}
    for key in ("task_ref","status","reason","route"):
        raw=row.get(key)
        if isinstance(raw,str) and len(raw)<=128 and re.fullmatch(r"[A-Za-z0-9._:-]+",raw): value[key]=raw
    for key in ("created_at","updated_at"):
        raw=row.get(key)
        if isinstance(raw,str) and len(raw)<=40 and re.fullmatch(r"[0-9TtZz:+. -]+",raw): value[key]=raw
    if row.get("source") in {"qq_group_activity","qq_private_activity"}: value["source"]=row["source"]
    value["scope_name"]=scope_name
    return value if value.get("task_ref") else None

def _time_key(value):
    return str(value or "")

def _scope_snapshot(route, group_id=None, limit=50):
    rt,scope=_runtime_instance(route)
    name=("主人本地范围" if route is None else f"群 {group_id or route}")
    runs=rt.list_runs(route=scope,limit=limit)
    if isinstance(runs,dict): runs=runs.get("runs",[])
    if not isinstance(runs,list): raise ValueError("runs_unavailable")
    safe_runs=[]
    for row in runs:
        if not isinstance(row,dict): continue
        item=_public_run(row)
        item["scope_name"]=name
        if group_id is not None: item["group_id"]=str(group_id)[:64]
        safe_runs.append(item)
    activity_result=rt.list_activity(route=scope,limit=limit)
    if not isinstance(activity_result,dict) or activity_result.get("status")!="ok":
        raise ActivityUnavailable(name)
    activities=activity_result.get("activities",[])
    if not isinstance(activities,list): raise ActivityUnavailable(name)
    safe_activities=[v for v in (_public_activity(x,name) for x in activities) if v]
    return safe_runs,safe_activities

class ActivityUnavailable(Exception):
    def __init__(self,scope_name): self.scope_name=scope_name

def _private_scope_runtimes():
    """Resolve enabled private profiles through the runtime's existing identity gate."""
    sys.path.insert(0, str(PROJECT / "tools/companion-runtime"))
    from companion_visible_agent import _admitted_private_runtime, OWNER_SESSION
    scopes=[]; failures=[]
    try:
        primary=_admitted_private_runtime(PROFILE,OWNER_SESSION,read_only=True)
        scopes.append((primary,"主人私聊"))
    except Exception:
        failures.append({"scope":"主人私聊","reason":"该私聊范围暂不可读取"})
    base=PROFILE/"private-routes"
    try:
        if base.is_symlink() or not base.is_dir() or base.resolve(strict=True)!=base.absolute():
            return scopes,failures
        children=sorted(base.iterdir(),key=lambda p:p.name)
    except FileNotFoundError:
        return scopes,failures
    except Exception:
        failures.append({"scope":"私聊配置","reason":"私聊配置列表暂不可读取"}); return scopes,failures
    for child in children[:100]:
        if child.is_symlink() or not child.is_dir(): continue
        try:
            if child.resolve(strict=True).parent!=base.resolve(strict=True): continue
            cfg={}
            for name in ("config.json","model-private.json","qq-private.json","worker-private.json"):
                path=child/name
                st=path.lstat()
                if path.is_symlink() or not path.is_file() or st.st_size>65536: raise ValueError("config_unavailable")
                value=json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(value,dict): raise ValueError("config_invalid")
                cfg[name]=value
            config,model_cfg,qq,worker=(cfg[name] for name in ("config.json","model-private.json","qq-private.json","worker-private.json"))
            session=model_cfg.get("thread_id")
            if any(item.get("enabled") is not True or item.get("paused") is True for item in (config,model_cfg,qq,worker)):
                continue
            if (not isinstance(session,str) or not session or qq.get("thread_id")!=session
                    or worker.get("thread_id")!=session or config.get("thread_id")!=session):
                raise ValueError("identity_mismatch")
            stop=child/"worker-private.user-stop"
            if stop.exists():
                if stop.is_symlink() or not stop.is_file(): raise ValueError("stop_marker_invalid")
                continue
            runtime=_admitted_private_runtime(child,session,read_only=True)
            identity=getattr(runtime,"_private_identity",None)
            if not identity: raise ValueError("identity_mismatch")
            scopes.append((runtime,"QQ私聊 "+identity["peer_id"]))
        except Exception:
            failures.append({"scope":"私聊配置 "+child.name[:64],"reason":"该私聊范围暂不可读取"})
    return scopes,failures

def _aggregate_snapshot(route_filter=None, limit=50, private_only=False):
    limit=min(max(int(limit),1),50)
    scopes=[]; failures=[]
    if private_only:
        private_scopes,failures=_private_scope_runtimes()
        scopes.extend((runtime,None,False,label) for runtime,label in private_scopes)
    elif route_filter is None:
        private_scopes,failures=_private_scope_runtimes()
        scopes.extend((runtime,None,False,label) for runtime,label in private_scopes)
        try: scopes.extend((r["key"],r.get("group_id"),bool(r.get("unavailable")),None) for r in _active_routes())
        except Exception: return {"status":"unavailable","runs":[],"activities":[],"partial_failures":[{"scope":"全部范围","reason":"路由列表不可用"}],"synced_at":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime())}
    else:
        scopes.append((route_filter,None,False,None))
    runs=[]; activities=[]
    for entry in scopes:
        if len(entry)==4: route,group_id,unavailable,custom_label=entry
        else: route,group_id,unavailable=entry;custom_label=None
        is_private_runtime=hasattr(route,"list_runs")
        if is_private_runtime:
            runtime=route;scope=None;label=custom_label or "QQ私聊"
        else:
            runtime,scope=_runtime_instance(route)
            label="主人本地范围" if route is None else f"群 {group_id or route}"
        if unavailable:
            failures.append({"scope":label,"reason":"该活动范围暂不可读取"})
            continue
        try:
            if is_private_runtime:
                rows=runtime.list_runs(route=scope,limit=limit)
                if isinstance(rows,dict): rows=rows.get("runs",[])
                if not isinstance(rows,list): raise ValueError("runs_unavailable")
                scoped_runs=[_public_run(row) for row in rows if isinstance(row,dict)]
                for row in scoped_runs: row["scope_name"]=label
                activity_result=runtime.list_activity(route=scope,limit=limit)
                if not isinstance(activity_result,dict) or activity_result.get("status")!="ok": raise ActivityUnavailable(label)
                scoped_activities=[item for item in (_public_activity(row,label) for row in activity_result.get("activities",[])) if item]
            else:
                scoped_runs,scoped_activities=_scope_snapshot(route,group_id,limit)
            runs.extend(scoped_runs); activities.extend(scoped_activities)
        except ActivityUnavailable:
            failures.append({"scope":label,"reason":"静默活动暂不可读取"})
            try:
                rt,scope=(runtime,None) if is_private_runtime else _runtime_instance(route)
                rows=rt.list_runs(route=scope,limit=limit)
                if isinstance(rows,dict): rows=rows.get("runs",[])
                if not isinstance(rows,list): raise ValueError()
                for row in rows:
                    if not isinstance(row,dict): continue
                    item=_public_run(row); item["scope_name"]=label
                    if group_id is not None: item["group_id"]=str(group_id)[:64]
                    runs.append(item)
            except Exception: failures[-1]["reason"]="任务与静默活动暂不可读取"
        except Exception:
            failures.append({"scope":label,"reason":"该范围暂不可读取"})
    runs.sort(key=lambda x:_time_key(x.get("updated_at") or x.get("created_at")),reverse=True)
    activities.sort(key=lambda x:_time_key(x.get("updated_at") or x.get("created_at")),reverse=True)
    return {"status":"partial" if failures else "ok","runs":runs[:limit],"activities":activities[:limit],"partial_failures":failures,"synced_at":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime())}

def _active_routes():
    from bridge import CompanionBridge, _read_json
    bridge=CompanionBridge(PROJECT,PROFILE,surface="owner")
    manifest=_read_json(PROFILE/"companion-routes.json")
    routes=[]
    for entry in manifest.get("groups",[]):
        key=entry.get("key") if isinstance(entry,dict) else None
        if not isinstance(key,str): continue
        try:
            binding=bridge._resolve_route(key,require_active=True)
            routes.append({"key":key,"group_id":binding["config"]["group_id"]})
        except Exception:
            try: bridge._resolve_route(key,require_active=False)
            except Exception:
                group_id=entry.get("group_id") if isinstance(entry,dict) else None
                routes.append({"key":key,"group_id":str(group_id)[:64] if group_id is not None else key,"unavailable":True})
    return routes[:100]

def _event_trace_scopes():
    """Build the owner-visible scope allowlist only from current validated bindings."""
    scopes={}
    try:
        private,_=_private_scope_runtimes()
        for runtime,label in private:
            identity=getattr(runtime,"_private_identity",None)
            if not isinstance(identity,dict): continue
            session,owner,bot=(identity.get("session_id"),identity.get("peer_id"),identity.get("bot_id"))
            if all(isinstance(value,str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}",value) for value in (session,owner,bot)):
                scopes[f"private:{session}:{owner}:{bot}"]=label
    except Exception:
        pass
    try:
        from bridge import CompanionBridge
        bridge=CompanionBridge(PROJECT,PROFILE,surface="owner")
        for route in _active_routes():
            key=route.get("key") if isinstance(route,dict) else None
            if not isinstance(key,str): continue
            try: binding=bridge._resolve_route(key,require_active=True)
            except Exception: continue
            config=binding.get("config",{})
            session,group,bot=(binding.get("session_id"),config.get("group_id"),config.get("bot_id"))
            if all(isinstance(value,str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}",value) for value in (session,group,bot)):
                scopes[f"group:{session}:{group}:{bot}"]=f"群 {group}"
    except Exception:
        pass
    return scopes

def _growth_routes():
    from bridge import CompanionBridge
    routes={}
    bindings,_=_private_scope_runtimes()
    for runtime,label in bindings:
        identity=runtime._private_identity
        if isinstance(identity,dict):
            key="owner" if runtime.runtime_root==PROFILE else runtime.runtime_root.name
            routes[key]=(label,runtime.runtime_root,dict(personaId="wakaba_mutsumi",kind="private",
                sessionId=identity["session_id"],conversationId=identity["peer_id"],botId=identity["bot_id"]))
    bridge=CompanionBridge(PROJECT,PROFILE,surface="owner")
    for row in _active_routes():
        key=row["key"]
        try: binding=bridge._resolve_route(key,require_active=True)
        except (ValueError,OSError): continue
        config=binding["config"]
        routes[key]=(f'群 {config["group_id"]}',binding["runtime_root"],dict(personaId="wakaba_mutsumi",kind="group",
            sessionId=binding["session_id"],conversationId=config["group_id"],botId=config["bot_id"]))
    return routes

def _growth_request(route, payload=None):
    from persona_growth import grow
    routes=_growth_routes()
    if route not in routes:
        return 404,{"error":"route_unavailable"}
    _,root,scope=routes[route]
    status,result=grow(PROJECT,root,scope,payload)
    if payload is None and status==200:
        result["routes"]=[{"key":key,"label":value[0]} for key,value in routes.items()]
    return status,result

def _feedback_request(route, payload=None):
    from persona_feedback import feedback
    routes=_growth_routes()
    if route not in routes:
        return 404,{"error":"route_unavailable"}
    _,root,scope=routes[route]
    status,result=feedback(PROJECT,root,scope,payload)
    if payload is None and status==200:
        result["routes"]=[{"key":key,"label":value[0]} for key,value in routes.items()]
    return status,result


def _trial_request(route, payload=None):
    from persona_trial import trials
    routes=_growth_routes()
    if route not in routes:
        return 404,{"error":"route_unavailable"}
    _,root,scope=routes[route]
    status,result=trials(PROJECT,root,scope,payload)
    return status,result


def _learning_routes():
    """Owner-admin view of current validated bindings, including paused tools.

    Reading a paused conversation's records never resumes its receiver. These
    bindings stay administrative context, not separate identities for Nai.
    """
    from admin_config import available_scopes
    from bridge import CompanionBridge
    bindings=available_scopes(PROJECT,PROFILE)
    bridge=CompanionBridge(PROJECT,PROFILE,surface="owner")
    routes={}
    for key,row in bindings.items():
        if row["kind"]=="private":
            scope=dict(personaId="wakaba_mutsumi",kind="private",sessionId=row["session"],
                       conversationId=row["peer"],botId=row["bot"])
        else:
            try: binding=bridge._resolve_route(key,require_active=False)
            except (ValueError,OSError): continue
            config=binding["config"]
            scope=dict(personaId="wakaba_mutsumi",kind="group",sessionId=binding["session_id"],
                       conversationId=config["group_id"],botId=config["bot_id"])
        routes[key]=(row["label"],row["root"],scope)
    return routes


def _learning_home_request(route=None,payload=None,day=None,authorize_owner=None):
    from persona_learning_home import learning_home
    if route is None:
        if payload is not None:return 400,{"error":"learning_correction_requires_source"}
        try:
            if not callable(authorize_owner) or authorize_owner() is not True:
                return 403,{"error":"owner_authorization_required"}
        except Exception:return 403,{"error":"owner_authorization_required"}
        routes=_learning_routes()
        from persona_personal_learning import personal_learning_home
        return personal_learning_home(PROJECT,routes,day=day,authorize_owner=authorize_owner)
    routes=_learning_routes()
    if route not in routes:return 404,{"error":"route_unavailable"}
    _,root,scope=routes[route]
    status,result=learning_home(PROJECT,root,scope,payload,day=day)
    if payload is None and status==200:result["routes"]=[{"key":key,"label":value[0]} for key,value in routes.items()]
    return status,result


def _acquired_self_request(payload=None):
    from persona_acquired_self import acquired_self
    routes = dict(_learning_routes())
    # Use the canonical hook binding, never the calling engineering chat.
    from desktop_hook import (PROJECT_ROOT as DESKTOP_PROJECT, PROFILE_ROOT as DESKTOP_PROFILE,
                              TARGET_SESSION_ID, OWNER_SESSION_ID)
    owner = routes.get("owner")
    if (Path(PROJECT).resolve() == Path(DESKTOP_PROJECT).resolve()
            and Path(PROFILE).resolve() == Path(DESKTOP_PROFILE).resolve()
            and isinstance(owner, tuple) and len(owner) == 3
            and Path(owner[1]).resolve() == Path(PROFILE).resolve()
            and owner[2].get("sessionId") == OWNER_SESSION_ID):
        routes["owner_desktop"] = ("奈的桌面交流", PROFILE, {
            "personaId": "wakaba_mutsumi", "sessionId": OWNER_SESSION_ID,
            "kind": "desktop", "conversationId": TARGET_SESSION_ID, "botId": "nai"})
    return acquired_self(PROJECT, routes, payload)

def _question_clue_request(fields, *, save):
    required = {"route_id", "question_id", "revision"}
    if save:
        required |= {"text", "request_id"}
    if set(fields) != required:
        return 400, {"error": "invalid_request"}
    route, qid, revision = (fields[key] for key in ("route_id", "question_id", "revision"))
    if not isinstance(route, str) or not isinstance(qid, str) or not re.fullmatch("[0-9a-f]{32}", qid):
        return 400, {"error": "invalid_request"}
    if not save and isinstance(revision, str) and re.fullmatch("[1-9][0-9]{0,8}", revision):
        revision = int(revision)
    if type(revision) is not int or not 1 <= revision < 1_000_000_000:
        return 400, {"error": "invalid_revision"}
    binding = _learning_routes().get(route)
    if binding is None:
        return 404, {"error": "route_unavailable"}
    from persona_question_clue import question_clues
    _, root, scope = binding
    payload = {k: fields[k] for k in ("text", "request_id")} if save else None
    return question_clues(PROJECT, root, scope, qid, revision, payload)


def _review_request(route, payload=None):
    from persona_review import review
    routes=_growth_routes()
    if route not in routes:
        return 404,{"error":"route_unavailable"}
    _,root,scope=routes[route]
    return review(PROJECT,root,scope,payload)


def _task_file_binding(route):
    routes=_growth_routes()
    if route not in routes:
        raise ValueError("route_unavailable")
    _,root,scope=routes[route]
    if scope["kind"]=="private":
        database=root/"qq-worker-state/deferred-tasks.sqlite"
    else:
        import hashlib
        identity=hashlib.sha256(json.dumps(dict(sessionId=scope["sessionId"],groupId=scope["conversationId"],
            botId=scope["botId"],accountId=scope["botId"]),separators=(",",":")).encode()).hexdigest()
        database=root/"qq-group-worker-state"/f"deferred-{identity}.sqlite"
    return database,scope,routes


def _task_files_request(route, task_id=None, variant="original"):
    from persona_task_files import list_task_files,read_task_file
    try:
        database,scope,routes=_task_file_binding(route)
    except ValueError:
        return 404,{"error":"route_unavailable"}
    if task_id is None:
        result=list_task_files(database,scope=scope,limit=50)
        result["routes"]=[dict(key=key,label=value[0]) for key,value in routes.items()]
        return 200,result
    if not isinstance(task_id,str) or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}",task_id):
        return 400,{"error":"task_id_invalid"}
    if variant not in {"original","preview"}:
        return 400,{"error":"variant_invalid"}
    result=read_task_file(database,task_id,scope=scope,variant=variant)
    if isinstance(result.get("data"),bytes):
        return 200,result
    return (404 if result.get("status") in {"missing","not_found","unavailable"} else 409),result


def _repair_proposer(request):
    import persona_repairs as repairs
    from persona_repair_service import SOURCE_ALLOWLIST
    return repairs.run_codex_readonly(PROJECT,request["issue_summary_untrusted"],SOURCE_ALLOWLIST)


def _repair_escalation():
    return dict(owner="奈工程负责人",thread_id="50c3cbdc-339d-5d51-b154-8b696f0d2051",
        entry="原工程聊天 / NAI-QQFIX-20261121；后台此工单保留问题和诊断",
        next_action="由原工程负责人接续诊断；扩大自动修复范围、生产重启或额外权限须明确处理，不自动执行。")


def _repairs_request(payload=None):
    import persona_repair_service as service
    service.configure_model_runner(_repair_proposer)
    if payload is None:
        code,value=service.handle(PROJECT,PROFILE)
        value["automatic_source_allowlist"]=list(service.SOURCE_ALLOWLIST)
        value["escalation"]=_repair_escalation()
        value["proposer_binding"]="codex_readonly_patch" if service._MODEL_RUNNER is _repair_proposer else "not_yet_invoked"
        return code,value
    if not isinstance(payload,dict):return 400,{"error":"repair_payload_invalid"}
    if payload.get("action")=="get" and set(payload)=={"action","ticket_id"}:
        ticket_id=payload["ticket_id"]
        if not isinstance(ticket_id,str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}",ticket_id):
            return 400,{"error":"repair_ticket_invalid"}
        database=PROFILE/"qq-worker-state"/service.DATABASE_NAME
        if not database.is_file() or database.is_symlink():return 404,{"error":"repair_ticket_not_found"}
        with closing(sqlite3.connect(database.as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
            db.row_factory=sqlite3.Row
            row=db.execute("SELECT * FROM repair_tickets WHERE ticket_id=?",(ticket_id,)).fetchone()
            if not row:return 404,{"error":"repair_ticket_not_found"}
            import persona_repairs as repairs
            ticket=repairs._ticket(row)
            if ticket.get("status") in {"waiting_owner","failed"}:
                ticket["waiting_for"]=_repair_escalation()
            return 200,{"ticket":ticket}
    if set(payload)!={"action","summary","sourceMessageId","linkedRun"} or payload.get("action")!="submit":
        return 400,{"error":"repair_payload_invalid"}
    # The server, never the QQ request, binds a repair to the original owner route
    # and a real deferred capability invocation created by that route.
    try:
        config=json.loads((PROFILE/"qq-private.json").read_text(encoding="utf-8"))
        database=PROFILE/"qq-worker-state/deferred-tasks.sqlite"
        with closing(sqlite3.connect(database.as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
            row=db.execute("SELECT input_json FROM deferred_tasks WHERE task_id=? AND session_id=? AND conversation_kind='private' AND conversation_id=? AND bot_id=?",
                (payload["linkedRun"],config["thread_id"],config["master_qq"],config["bot_qq"])).fetchone()
        source=json.loads(row[0]) if row else {}
        if (source.get("capability")!="engineering_repair" or source.get("sourceSenderId")!=config["master_qq"]
                or str(source.get("sourceMessageId"))!=str(payload["sourceMessageId"])):
            return 403,{"error":"repair_owner_source_required"}
        from persona_repairs import classify_message
        if classify_message(payload["summary"])!="repair_request":return 400,{"error":"repair_request_not_explicit"}
    except (OSError,ValueError,KeyError,sqlite3.Error):return 403,{"error":"repair_owner_source_required"}
    service.configure_model_runner(_repair_proposer)
    return service.handle(PROJECT,PROFILE,{**payload,"_bridge_auth":service.TRUSTED_PRIMARY_PRIVATE_BRIDGE})

def _autonomous_trace_deliveries(rows):
    path = PROFILE / "qq-worker-state" / "deferred-tasks.sqlite"
    if path.is_symlink() or not path.is_file() or path.resolve(strict=True) != path.absolute():
        return {}
    tasks = {row[4]: (row[0], row[5]) for row in rows
             if row[1].startswith("result:") and row[2] == "task_result" and row[0].startswith("private:")
             and isinstance(row[4], str) and len(row[4]) <= 128 and isinstance(row[5], str)}
    if not tasks:
        return {}
    marks = ",".join("?" for _ in tasks)
    try:
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=0.25)) as db:
            deliveries = db.execute(
                "SELECT d.task_id,'private:'||t.session_id||':'||t.conversation_id||':'||t.bot_id,t.result_id,"
                "d.target_kind,d.state,d.reason FROM companion_autonomous_deliveries d "
                "JOIN deferred_tasks t USING(task_id) WHERE t.conversation_kind='private' AND d.artifact_sha256=t.result_hash "
                f"AND d.task_id IN ({marks}) ORDER BY d.target_kind", tuple(tasks)).fetchall()
    except sqlite3.OperationalError:
        return {}
    output = {}
    for task_id, scope, result_id, target, state, reason in deliveries:
        if (tasks[task_id] != (scope,result_id) or target not in {"private","qzone"}
                or state not in {"pending","attempted","accepted","unknown","unavailable","rejected"}):
            continue
        item = {"target":target,"state":"unknown" if state=="attempted" else state}
        if state=="attempted":
            item["reason"]="attempt_interrupted"
        elif isinstance(reason,str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}",reason):
            item["reason"]=reason
        output.setdefault((task_id,scope,result_id),[]).append(item)
    return output

def _event_trace(limit=50):
    limit=min(max(int(limit),1),50)
    scopes=_event_trace_scopes()
    if not scopes:
        return {"schema":"nai-event-trace-v1","observed_at":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime()),"events":[],"status":"no_scopes"}
    path=PROFILE/"qq-worker-state"/"companion-events.sqlite"
    if not path.exists() and not path.is_symlink():
        return {"schema":"nai-event-trace-v1","observed_at":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime()),"events":[],"status":"not_observed"}
    if path.is_symlink() or not path.is_file() or path.resolve(strict=True)!=path.absolute():
        raise FileNotFoundError("event_trace_store_unavailable")
    uri=path.as_uri()+"?mode=ro"
    with closing(sqlite3.connect(uri,uri=True,timeout=0.25)) as db:
        db.execute("PRAGMA query_only=ON")
        marks=",".join("?" for _ in scopes)
        rows=db.execute(
            "SELECT scope,event_id,kind,seq,task_id,result_id,run_id,state,execution_state,send_state,created_at,claimed_at,settled_at,"
            "reconciliation_reason='owner_recovery_pending' "
            f"FROM companion_event_fifo WHERE scope IN ({marks}) AND length(event_id)<=256 AND length(kind)<=128 ORDER BY seq DESC LIMIT ?",
            (*scopes.keys(),limit)).fetchall()
    deliveries=_autonomous_trace_deliveries(rows)
    events=[]
    for row in reversed(rows):
        scope,event_id,kind,seq,task_id,result_id,run_id,state,execution_state,send_state,created_at,claimed_at,settled_at,recovery_pending=row
        if scope not in scopes or not isinstance(event_id,str) or len(event_id)>256 or not isinstance(kind,str) or len(kind)>128 or type(seq) is not int: continue
        item={"event_id":event_id,"kind":kind,"seq":seq,"scope_label":scopes[scope]}
        if recovery_pending: item["recovery_pending"]=True
        if (task_id,scope,result_id) in deliveries:
            item["deliveries"]=deliveries[(task_id,scope,result_id)]
        for key,value in (("task_id",task_id),("result_id",result_id),("run_id",run_id),("state",state),
                          ("execution_state",execution_state),("send_state",send_state),
                          ("created_at",created_at),("claimed_at",claimed_at),("settled_at",settled_at)):
            if value is None or isinstance(value,(str,int)) and (not isinstance(value,str) or len(value)<=256): item[key]=value
        events.append(item)
    return {"schema":"nai-event-trace-v1","observed_at":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime()),"events":events,"status":"ok"}


def _persona_snapshot():
    from persona_status import build_persona_status
    return build_persona_status(PROJECT,PROFILE)


def _admin_bridge():
    from bridge import CompanionBridge
    marker=PROFILE/".gptniang-test-profile"
    isolated=marker.is_file() and not marker.is_symlink() and marker.resolve()==marker
    return CompanionBridge(PROJECT,PROFILE,surface="owner",invoker=(lambda *_: None) if isolated else None)


def _admin_plugins(payload=None):
    from admin_config import ConfigError
    names={"nai-drawing":"绘画","nai-vision":"视觉识别","nai-qzone":"QQ 空间"}
    bridge=_admin_bridge()
    manager=str(PROJECT/"tools/companion-runtime/companion_manage.mjs")
    def call(action,id):
        return bridge._run_json_command([manager,"capability-plugin",action,id,"--root",str(PROFILE)],PROJECT)
    if payload is not None:
        if (set(payload)!={"id","action"} or not isinstance(payload.get("id"),str) or payload["id"] not in names
                or payload.get("action") not in ("enable","disable","detach")):
            raise ConfigError("invalid_request")
        result=call(payload["action"],payload["id"])
        if result.get("status") in ("draining","refused"):
            raise ConfigError(result.get("reason") or result["status"],409)
        if result.get("status") not in ("enabled","disabled","detached"):
            raise ConfigError("plugin_action_unavailable",503)
    plugins=[]
    for id,label in names.items():
        result=call("status",id)
        status=result.get("status")
        plugins.append({"id":id,"label":label,"status":status if status in ("enabled","disabled","detached") else "unavailable",
                        "available":result.get("supplied") is True,"in_flight":result.get("in_flight"),"reason":result.get("reason")})
    from admin_bilibili import bilibili
    try:
        bili_status="authorized" if bilibili(PROJECT,PROFILE).get("configured") else "authorization_required"
    except ConfigError:
        bili_status="unavailable"
    plugins += [{"id":"voice","label":"朗读与唱歌","status":"paused","available":False,"in_flight":None},
                {"id":"bilibili","label":"B 站","status":bili_status,"available":False,"in_flight":None}]
    return {"plugins":plugins}


def _admin_request(endpoint,query=None,payload=None):
    from admin_config import ConfigError, config, scoped
    try:
        if endpoint=="/api/admin-plugins":
            if query: raise ConfigError("invalid_request")
            return 200,_admin_plugins(payload)
        if endpoint=="/api/admin-bilibili":
            if query: raise ConfigError("invalid_request")
            from admin_bilibili import bilibili
            return 200,bilibili(PROJECT,PROFILE,payload)
        if endpoint=="/api/admin-private-route":
            if (payload is None or set(payload)!={"peer_id","apply"} or type(payload.get("apply")) is not bool
                    or not isinstance(payload.get("peer_id"),str) or not re.fullmatch(r"[1-9][0-9]{4,14}",payload["peer_id"])):
                raise ConfigError("invalid_private_qq")
            bridge=_admin_bridge()
            args=[str(PROJECT/"tools/companion-runtime/companion_manage.mjs"),"private-configure","--root",str(PROFILE),"--peer",payload["peer_id"]]
            result=bridge._run_json_command(args+(["--apply"] if payload["apply"] else []),PROJECT)
            status=result.get("status")
            if status not in ("review","configured","already_configured","existing_primary"):
                raise ConfigError(status if isinstance(status,str) and re.fullmatch(r"[a-z_]{1,60}",status) else "route_config_unavailable",409)
            import hashlib
            scope_id="owner" if status=="existing_primary" else "private-"+hashlib.sha256(payload["peer_id"].encode()).hexdigest()[:12]
            return 200,{"status":status,"scope":scope_id,"peer_id":payload["peer_id"]}
        params=parse_qs(query,strict_parsing=True,max_num_fields=1) if query else {}
        if set(params)-{"scope"} or any(len(values)!=1 for values in params.values()):
            raise ConfigError("invalid_request")
        scope_id=payload.get("scope") if payload is not None else params.get("scope",["owner"])[0]
        if endpoint=="/api/admin-services":
            from admin_services import service_action, service_status
            _,scope=scoped(PROJECT,PROFILE,scope_id)
            if payload is None:
                status=service_status(PROJECT,PROFILE,scope)
                return 200,{k:status[k] for k in ("state","actions","reason","ready","active","pending","attempting","unknown") if k in status}
            if set(payload)!={"scope","action"} or payload.get("action") not in ("start","stop","pause","resume"):
                raise ConfigError("invalid_request")
            return 200,service_action(PROJECT,PROFILE,scope,payload["action"])
        if endpoint=="/api/admin-config/apply":
            if payload is None or set(payload)!={"scope","revision"}:
                raise ConfigError("invalid_request")
            from admin_services import apply_reload
            return 200,config(PROJECT,PROFILE,scope_id,payload,apply_reload=apply_reload)
        if payload is not None and not ("changes" in payload or payload.get("discard") is True):
            raise ConfigError("invalid_request")
        return 200,config(PROJECT,PROFILE,scope_id,payload)
    except ConfigError as error:
        return error.status,error.payload
    except (TypeError,ValueError):
        return 400,{"error":"invalid_request"}
    except Exception:
        return 503,{"error":"admin_unavailable"}

def _shutdown_runtimes():
    """Stop only AgentRuntime objects already created by this panel process."""
    global _runtime_shutdown
    if _runtime_shutdown: return
    _runtime_shutdown=True
    instances=[]
    if _runtime is not None: instances.append(_runtime)
    instances.extend(_group_runtimes.values())
    seen=set()
    for instance in instances:
        if id(instance) in seen: continue
        seen.add(id(instance))
        shutdown=getattr(instance,"shutdown",None)
        if callable(shutdown):
            try: shutdown()
            except Exception: pass

atexit.register(_shutdown_runtimes)

def _public_run(row):
    allowed={"run_id","source","route","task_ref","status","created_at","updated_at","worker_pid","cli_pid","thread_id","result_text","error_code","delivery_status","deferred_status","consumption_state","receipt_state"}
    result={k:row[k] for k in allowed if k in row and isinstance(row[k],(str,int,type(None)))}
    if type(row.get("native_visible")) is bool: result["native_visible"]=row["native_visible"]
    events=[]
    for event in row.get("events",[])[-100:] if isinstance(row.get("events"),list) else []:
        if not isinstance(event,dict): continue
        item={k:event[k] for k in ("type","timestamp","turn","item_type","stage") if k in event and isinstance(event[k],(str,int))}
        if item: events.append(item)
    result["events"]=events
    actions=[]
    for action in row.get("actions",[])[:8] if isinstance(row.get("actions"),list) else []:
        if (not isinstance(action,dict) or not isinstance(action.get("action_id"),str)
                or not re.fullmatch(r"act_[0-9a-f]{64}",action["action_id"])
                or action.get("kind") not in {"reply","close","start_task"}
                or action.get("status") not in {"accepted","unknown","refused","silent","attempting","queued"}
                or action.get("status")=="queued" and action.get("kind")!="start_task"):
            continue
        item={"action_id":action["action_id"],"kind":action["kind"],"status":action["status"]}
        if type(action.get("turn_closed")) is bool: item["turn_closed"]=action["turn_closed"]
        actions.append(item)
    if actions: result["actions"]=actions
    if type(row.get("turn_closed")) is bool: result["turn_closed"]=row["turn_closed"]
    artifacts=[]
    for artifact in row.get("artifacts",[])[:20] if isinstance(row.get("artifacts"),list) else []:
        if isinstance(artifact,dict) and isinstance(artifact.get("artifact_id"),str) and isinstance(artifact.get("sha256"),str):
            artifacts.append({"artifact_id":artifact["artifact_id"][:160],"sha256":artifact["sha256"][:64]})
    if artifacts: result["artifacts"]=artifacts
    if isinstance(result.get("result_text"),str): result["result_text"]=result["result_text"][:32768]
    if isinstance(result.get("source"),str) and result["source"] not in {"plugin","qq_private","qq_group","qq_drawing"}: result["source"]="unknown"
    return result

class Handler(BaseHTTPRequestHandler):
    server_version="GPTNiangPanel/1.1"
    def log_message(self, *_): pass
    def _json(self, code, value):
        data=json.dumps(value,ensure_ascii=False,separators=(",",":")).encode(); self.send_response(code); self.send_header("Content-Type","application/json; charset=utf-8"); self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(data))); self.end_headers(); self.wfile.write(data)
    def _valid_host(self):
        descriptor=_listener_descriptor()
        return bool(descriptor and self.headers.get("Host","").lower() in {f"127.0.0.1:{descriptor['port']}",f"localhost:{descriptor['port']}"})
    def _origin(self):
        return f"http://{self.headers.get('Host','').lower()}"
    def _auth(self):
        d=_listener_descriptor(); auth=self.headers.get("Authorization","")
        token=auth.removeprefix("Bearer ")
        origin=self.headers.get("Origin")
        self._auth_kind=None
        if not d or not auth.startswith("Bearer ") or not TOKEN.fullmatch(token) or (origin is not None and origin!=self._origin()): return False
        csrf=self.headers.get("X-CSRF-Token","")
        if not csrf.isascii() or not secrets.compare_digest(token,csrf):
            return False
        if secrets.compare_digest(token,d["token"]):
            self._auth_kind="local"
            return True
        with _auth_lock:
            if _sessions.get(token,0)>time.monotonic():
                self._auth_kind="browser"
                return True
        return False
    def _serve_static(self, filename, content_type):
        try:
            data = (PLUGIN / filename).read_bytes()
        except FileNotFoundError:
            return self._json(404, {"error": "not_found"})
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        if content_type.startswith("text/html"):
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; connect-src 'self'; img-src 'self' blob:; "
                             "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                             "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-cache" if content_type == "image/png" else "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def _browser_session(self):
        if self.headers.get("Origin")!=self._origin() or self.headers.get_content_type()!="application/json": return self._json(403,{"error":"origin_refused"})
        try:
            n=int(self.headers.get("Content-Length","-1"))
            if not 1<=n<=256: return self._json(400,{"error":"invalid_request"})
            self.connection.settimeout(3)
            value=json.loads(self.rfile.read(n)); code=value.get("code") if isinstance(value,dict) and set(value)=={"code"} else None
        except (ValueError,OSError): return self._json(400,{"error":"invalid_request"})
        if isinstance(value,dict) and set(value)=={"password"}:
            from web_password import verify_password
            with _auth_lock:
                now=time.monotonic()
                _password_attempts[:]=[stamp for stamp in _password_attempts if now-stamp<60]
                if len(_password_attempts)>=5:
                    return self._json(429,{"error":"login_rate_limited"})
                if not verify_password(value["password"]):
                    _password_attempts.append(now)
                    return self._json(403,{"error":"password_invalid"})
                token=_issue(_sessions,12*3600,64)
            return self._json(200,{"token":token,"expires_in":12*3600})
        if not isinstance(code,str) or not TOKEN.fullmatch(code): return self._json(403,{"error":"pairing_invalid"})
        with _auth_lock:
            if _pairings.pop(code,0)<=time.monotonic(): return self._json(403,{"error":"pairing_invalid"})
            token=_issue(_sessions,12*3600,64)
        return self._json(200,{"token":token,"expires_in":12*3600})
    def do_GET(self):
        if not self._valid_host(): return self._json(403,{"error":"host_refused"})
        if self.path=="/healthz": return self._json(200,{"status":"ok","service":SERVICE})
        parsed=urlsplit(self.path)
        pages = {"/": "companion_home/index.html", "/config": "admin_panel.html",
                 "/admin": "admin_panel.html", "/login": "web_login.html",
                 "/person": "persona_panel.html", "/agent": "agent_panel.html",
                 "/experiences": "persona_experiences.html"}
        if parsed.path in pages:
            return self._serve_static(pages[parsed.path], "text/html; charset=utf-8")
        if parsed.path == "/learning-home.js":
            return self._serve_static("learning_home_ui.js", "text/javascript; charset=utf-8")
        if parsed.path.startswith("/companion/"):
            asset = parsed.path.removeprefix("/companion/")
            if asset not in COMPANION_ASSETS:
                return self._json(404, {"error": "not_found"})
            return self._serve_static("companion_home/" + asset, COMPANION_ASSETS[asset])
        if not self._auth(): return self._json(403,{"error":"unauthorized"})
        if parsed.path in {"/api/admin-config","/api/admin-services","/api/admin-plugins","/api/admin-bilibili"}:
            return self._json(*_admin_request(parsed.path,parsed.query))
        if parsed.path=="/api/health":
            module=sys.modules.get("companion_growth_review")
            active=module.review_active_count() if module is not None else 0
            return self._json(200,{"status":"ok","version":PANEL_VERSION,"review_active_runs":active})
        if parsed.path=="/api/repairs":
            try:
                if parsed.query:return self._json(400,{"error":"invalid_request"})
                return self._json(*_repairs_request())
            except Exception:return self._json(503,{"error":"repairs_unavailable"})
        if parsed.path=="/api/task-files":
            try:
                query=parse_qs(parsed.query,strict_parsing=True,max_num_fields=3)
                if set(query)-{"route","task_id","variant"} or any(len(v)!=1 for v in query.values()):
                    return self._json(400,{"error":"invalid_request"})
                code,result=_task_files_request(query.get("route",["owner"])[0],query.get("task_id",[None])[0],query.get("variant",["original"])[0])
                if code!=200 or "data" not in result:return self._json(code,result)
                payload=result["data"];mime=result.get("media_type")
                if mime not in {"image/png","image/jpeg","image/webp"}:return self._json(409,{"error":"invalid_image_type"})
                self.send_response(200);self.send_header("Content-Type",mime);self.send_header("Content-Length",str(len(payload)))
                self.send_header("Cache-Control","no-store");self.send_header("X-Content-Type-Options","nosniff")
                self.send_header("X-Artifact-SHA256",result["sha256"]);self.end_headers();self.wfile.write(payload);return
            except (ValueError,KeyError):return self._json(400,{"error":"invalid_request"})
            except Exception:return self._json(503,{"error":"task_files_unavailable"})
        if parsed.path == "/api/wake-history":
            try:
                fields = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=1)
                if fields and (set(fields) != {"day"} or len(fields["day"]) != 1
                               or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", fields["day"][0])):
                    return self._json(400, {"error": "invalid_day"})
            except ValueError:
                return self._json(400, {"error": "invalid_request"})
            try:
                from persona_wake_history import wake_history
                return self._json(*wake_history(PROJECT, PROFILE, fields.get("day", [None])[0]))
            except Exception:
                return self._json(503, {"error": "wake_history_unavailable"})
        if parsed.path == "/api/question-clue":
            try:
                fields = parse_qs(parsed.query, strict_parsing=True, max_num_fields=3)
                if any(len(v) != 1 for v in fields.values()):
                    return self._json(400, {"error": "invalid_request"})
                return self._json(*_question_clue_request({k: v[0] for k,v in fields.items()}, save=False))
            except ValueError:
                return self._json(400, {"error": "invalid_request"})
            except Exception:
                return self._json(503, {"error": "question_clues_unavailable"})
        if parsed.path=="/api/acquired-self":
            if parsed.query:return self._json(400,{"error":"invalid_request"})
            try:return self._json(*_acquired_self_request())
            except Exception:return self._json(503,{"error":"acquired_self_unavailable"})
        if parsed.path=="/api/learning-home":
            try:
                query=parse_qs(parsed.query,strict_parsing=True,max_num_fields=2)
                if set(query)-{"route","day"} or any(len(v)!=1 for v in query.values()):return self._json(400,{"error":"invalid_request"})
                return self._json(*_learning_home_request(query.get("route",[None])[0],day=query.get("day",[None])[0],authorize_owner=self._auth))
            except (ValueError,KeyError):return self._json(400,{"error":"invalid_request"})
            except Exception:return self._json(503,{"error":"learning_home_unavailable"})
        if parsed.path in {"/api/growth","/api/growth-feedback","/api/growth-trial","/api/growth-review"}:
            try:
                query=parse_qs(parsed.query,strict_parsing=True,max_num_fields=1)
                if query and (set(query)!={"route"} or len(query["route"])!=1): return self._json(400,{"error":"invalid_request"})
                handler={"/api/growth":_growth_request,"/api/growth-feedback":_feedback_request,"/api/growth-trial":_trial_request,"/api/growth-review":_review_request}[parsed.path]
                return self._json(*handler(query.get("route",["owner"])[0]))
            except (ValueError,KeyError): return self._json(400,{"error":"invalid_request"})
            except Exception: return self._json(503,{"error":"growth_unavailable"})
        if parsed.path in {"/api/appearance", "/api/appearance/image", "/api/appearance/thumbnail"}:
            try:
                from persona_appearance import appearance
                if parsed.path!="/api/appearance":
                    query=parse_qs(parsed.query,strict_parsing=True,max_num_fields=1)
                    if set(query)!={"id"} or len(query["id"])!=1: return self._json(400,{"error":"invalid_request"})
                    code, result=appearance(PROJECT,PROFILE,parsed.path.rsplit("/",1)[-1],query["id"][0])
                    if code!=200: return self._json(code,result)
                    mime, payload=result
                    self.send_response(200); self.send_header("Content-Type",mime); self.send_header("Content-Length",str(len(payload)))
                    self.send_header("X-Content-Type-Options","nosniff"); self.send_header("Cache-Control","no-store"); self.end_headers()
                    self.wfile.write(payload); return
                if parsed.query: return self._json(400,{"error":"invalid_request"})
                return self._json(*appearance(PROJECT,PROFILE))
            except (ValueError,TypeError): return self._json(400,{"error":"invalid_request"})
            except Exception: return self._json(503,{"error":"appearance_unavailable"})
        if parsed.path=="/api/activity-settings":
            if parsed.query: return self._json(400,{"error":"invalid_request"})
            try:
                from persona_adjustments import activity_settings
                return self._json(200, activity_settings())
            except Exception:
                return self._json(503,{"error":"settings_unavailable"})
        if parsed.path in {"/api/drawing-settings", "/api/owner-setup"}:
            if parsed.query: return self._json(400,{"error":"invalid_request"})
            try:
                from persona_adjustments import drawing_settings, owner_setup_status
                read = drawing_settings if parsed.path == "/api/drawing-settings" else owner_setup_status
                return self._json(200, read())
            except Exception:
                return self._json(503,{"error":"settings_unavailable"})
        if parsed.path=="/api/role-card":
            if parsed.query: return self._json(400,{"error":"invalid_request"})
            try:
                from persona_adjustments import role_card_settings
                return self._json(200,role_card_settings())
            except Exception: return self._json(503,{"error":"persona_unavailable"})
        if parsed.path=="/api/private-attachments":
            try:
                query=parse_qs(parsed.query,strict_parsing=True,keep_blank_values=True,max_num_fields=1) if parsed.query else {}
                if set(query)-{"name"} or any(len(values)!=1 for values in query.values()):
                    return self._json(400,{"error":"invalid_request"})
                from persona_attachments import AttachmentRefused, list_owner_attachments
                try: return self._json(200,list_owner_attachments(query.get("name",[""])[0]))
                except AttachmentRefused as exc: return self._json(exc.status,{"error":str(exc)})
            except (ValueError,TypeError): return self._json(400,{"error":"invalid_request"})
            except Exception: return self._json(503,{"error":"attachment_lookup_unavailable"})
        if parsed.path=="/api/persona-status":
            if parsed.query: return self._json(400,{"error":"invalid_request"})
            try: self._json(200,_persona_snapshot())
            except Exception: self._json(503,{"error":"persona_status_unavailable"})
            return
        if parsed.path=="/api/experiences":
            try:
                query=parse_qs(parsed.query,strict_parsing=True,keep_blank_values=True,max_num_fields=3)
                if set(query)-{"q","cursor","view"} or any(len(v)!=1 or len(v[0])>200 for v in query.values()):
                    return self._json(400,{"error":"invalid_request"})
                view=query.get("view",["exploration"])[0]
                if view=="daily":
                    from persona_daily_experiences import list_owner_daily_experiences as list_view
                elif view=="exploration":
                    from persona_experiences import list_owner_experiences as list_view
                else:
                    return self._json(400,{"error":"invalid_request"})
                result=list_view(authorize_owner=self._auth,query=query.get("q",[None])[0],
                                 cursor=query.get("cursor",[None])[0])
                if result["status"] in {"ok","empty"}:
                    result={**result,"views":["exploration","daily"]}
            except (ValueError,TypeError):
                return self._json(400,{"error":"invalid_request"})
            except Exception:
                return self._json(503,{"error":"experience_source_unavailable"})
            return self._json({"invalid":400,"denied":403,"unavailable":503}.get(result["status"],200),result)
        if parsed.path=="/api/routes":
            try: self._json(200,{"routes":_active_routes()})
            except Exception: self._json(503,{"error":"routes_unavailable"})
            return
        if parsed.path=="/api/event-trace":
            try:
                query=parse_qs(parsed.query,strict_parsing=True) if parsed.query else {}
                if set(query)-{"limit"} or any(len(values)!=1 for values in query.values()): return self._json(400,{"error":"invalid_request"})
                raw=query.get("limit",["50"])[0]
                if not raw.isascii() or not raw.isdigit() or not 1<=int(raw)<=50: return self._json(400,{"error":"invalid_request"})
                return self._json(200,_event_trace(int(raw)))
            except (ValueError,TypeError): return self._json(400,{"error":"invalid_request"})
            except Exception: return self._json(503,{"error":"event_trace_unavailable"})
        if parsed.path=="/api/admin-logs":
            from admin_config import ConfigError
            from admin_logs import list_logs
            try: return self._json(*list_logs(PROJECT,PROFILE,parsed.query))
            except ConfigError as error: return self._json(error.status,{"error":str(error)})
            except Exception: return self._json(503,{"error":"logs_unavailable"})
        if parsed.path!="/api/runs": return self._json(404,{"error":"not_found"})
        try:
            query=parse_qs(parsed.query,strict_parsing=True) if parsed.query else {}
            if set(query)-{"route","view"} or any(len(v)!=1 for v in query.values()): return self._json(400,{"error":"invalid_request"})
            route=query.get("route",[None])[0]; view=query.get("view",[None])[0]
            if view not in (None,"all","owner") or (view in ("all","owner") and route is not None): return self._json(400,{"error":"invalid_request"})
            self._json(200,_aggregate_snapshot(route_filter=route,limit=50,private_only=view=="owner"))
        except Exception: self._json(503,{"error":"runtime_unavailable"})
    def do_POST(self):
        if not self._valid_host(): return self._json(403,{"error":"host_refused"})
        if self.path=="/api/session": return self._browser_session()
        if not self._auth(): return self._json(403,{"error":"unauthorized"})
        if self.path=="/api/pair":
            if self._auth_kind!="local": return self._json(403,{"error":"local_credential_required"})
            with _auth_lock:
                code=_issue(_pairings,120,32)
            return self._json(200,{"code":code,"expires_in":120})
        try:
            n=int(self.headers.get("Content-Length","-1"));
            if self.path=="/api/appearance/upload":
                from persona_appearance import IMAGE_LIMIT, appearance
                if n<=0 or n>IMAGE_LIMIT: return self._json(413,{"error":"image_size_limit"})
                if self.headers.get_content_type()!="application/octet-stream": return self._json(415,{"error":"invalid_image_request"})
                self.connection.settimeout(15)
                data=self.rfile.read(n)
                if len(data)!=n:return self._json(400,{"error":"image_incomplete"})
                return self._json(*appearance(PROJECT,PROFILE,"upload",data))
            if n<0 or n>MAX_BODY: return self._json(413,{"error":"request_too_large"})
            obj=json.loads(self.rfile.read(n));
            if not isinstance(obj,dict): return self._json(400,{"error":"invalid_request"})
            if self.path == "/api/question-clue":
                return self._json(*_question_clue_request(obj, save=True))
            if self.path=="/api/acquired-self":
                return self._json(*_acquired_self_request(obj))
            if self.path=="/api/learning-home":
                route=obj.pop("route",None)
                if not isinstance(route,str):return self._json(400,{"error":"invalid_request"})
                return self._json(*_learning_home_request(route,obj))
            if self.path=="/api/repairs":return self._json(*_repairs_request(obj))
            if self.path in {"/api/admin-config","/api/admin-config/apply","/api/admin-services","/api/admin-plugins","/api/admin-bilibili","/api/admin-private-route"}:
                return self._json(*_admin_request(self.path,payload=obj))
            if self.path in {"/api/growth","/api/growth-feedback","/api/growth-trial","/api/growth-review"}:
                route=obj.pop("route",None)
                if not isinstance(route,str): return self._json(400,{"error":"invalid_request"})
                handler={"/api/growth":_growth_request,"/api/growth-feedback":_feedback_request,"/api/growth-trial":_trial_request,"/api/growth-review":_review_request}[self.path]
                return self._json(*handler(route,obj))
            if self.path=="/api/appearance":
                from persona_appearance import appearance
                return self._json(*appearance(PROJECT,PROFILE,"change",obj))
            if self.path in {"/api/activity-settings", "/api/drawing-settings", "/api/experience-correction", "/api/role-card"}:
                from persona_adjustments import AdjustmentRefused, activity_settings, correct_experience, drawing_settings, role_card_settings
                try:
                    action = {"/api/activity-settings": activity_settings, "/api/drawing-settings": drawing_settings,
                              "/api/experience-correction": correct_experience, "/api/role-card": role_card_settings}[self.path]
                    return self._json(200, action(obj))
                except AdjustmentRefused as exc:
                    return self._json(exc.status, {"error": str(exc)})
            if self.path=="/api/private-attachment-stop":
                from persona_attachments import AttachmentRefused, stop_owner_attachment
                try: return self._json(200,stop_owner_attachment(obj))
                except AttachmentRefused as exc: return self._json(exc.status,{"error":str(exc)})
            if self.path=="/api/tool":
                allowed={"gptniang_agent_start","gptniang_agent_list","gptniang_agent_get","gptniang_agent_cancel"}
                if set(obj)!={"name","arguments"} or obj.get("name") not in allowed or not isinstance(obj.get("arguments"),dict): return self._json(400,{"error":"invalid_request"})
                return self._json(200,_dispatch_runtime(obj["name"],obj["arguments"]))
            if self.path=="/api/start":
                if set(obj)-{"prompt","request_id","route"} or not {"prompt","request_id"}<=set(obj) or not isinstance(obj["prompt"],str) or not 1<=len(obj["prompt"])<=6000 or not isinstance(obj["request_id"],str) or not 1<=len(obj["request_id"])<=128: return self._json(400,{"error":"invalid_request"})
                route=obj.get("route"); rt,scope=_runtime_instance(route)
                run=_public_run(rt.start_run(obj["prompt"],request_id=obj["request_id"],route=scope))
                run["view_url"]="/agent"
                return self._json(200,run)
            if self.path=="/api/cancel":
                if set(obj)-{"run_id","route"} or "run_id" not in obj or not isinstance(obj["run_id"],str) or not 1<=len(obj["run_id"])<=128: return self._json(400,{"error":"invalid_request"})
                rt,scope=_runtime_instance(obj.get("route")); return self._json(200,_public_run(rt.cancel_run(obj["run_id"],route=scope)))
            self._json(404,{"error":"not_found"})
        except Exception: self._json(503,{"error":"request_failed"})

def serve():
    descriptor=_read_descriptor()
    if not descriptor or descriptor.get("pid") not in (-1,os.getpid()): return 2
    descriptor["pid"]=os.getpid(); descriptor["process_created"]=_process_created(os.getpid()); _write_descriptor(descriptor)
    server=None
    try:
        server=ThreadingHTTPServer(("127.0.0.1",descriptor["port"]),Handler)
        server.serve_forever()
        return 0
    finally:
        if server is not None: server.server_close()
        _shutdown_runtimes()

def serve_fixed(port=PORT, descriptor=None):
    global DESCRIPTOR, _service_descriptor
    if descriptor is not None:
        DESCRIPTOR=Path(descriptor)
    # Bind before publishing credentials. The OS owns the single-instance lease.
    class FixedServer(ThreadingHTTPServer):
        allow_reuse_address=False
        def server_bind(self):
            import socket
            if hasattr(socket,"SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
            super().server_bind()

    try:
        server=FixedServer(("127.0.0.1",port),Handler)
    except OSError:
        print("fixed_port_unavailable",file=sys.stderr,flush=True)
        return 2
    try:
        DESCRIPTOR.parent.mkdir(parents=True,exist_ok=True)
        value={"service":SERVICE,"version":PANEL_VERSION,"pid":os.getpid(),"port":server.server_port,
               "token":secrets.token_urlsafe(32),"created_at":int(time.time()),"process_created":_process_created(os.getpid())}
        _write_descriptor(value)
        _service_descriptor=value
        print(f"{SERVICE} ready: 127.0.0.1:{server.server_port}",flush=True)
        server.serve_forever()
        return 0
    finally:
        server.server_close()
        _service_descriptor=None
        _shutdown_runtimes()


def open_panel(*,open_browser=False,code_only=False):
    descriptor=_read_descriptor()
    unavailable={"status":"unavailable","view_url":ADDRESS,"reason":"fixed_service_not_ready"}
    if not descriptor or descriptor.get("service")!=SERVICE or descriptor.get("port")!=PORT:
        return unavailable
    try:
        receipt=_panel_http(descriptor,"POST","/api/pair",{})
    except (OSError,ValueError):
        return unavailable
    code=receipt.get("code") if receipt else None
    if not isinstance(code,str) or not TOKEN.fullmatch(code):
        return unavailable
    if code_only:
        return {"status":"ok","code":code}
    url=f"{ADDRESS}login#{code}"
    if open_browser:
        webbrowser.open(url,new=2)
    return {"status":"ok","view_url":url,"fixed_url":ADDRESS}


def _panel_http(descriptor,method,path,value=None):
    connection=http.client.HTTPConnection("127.0.0.1",descriptor["port"],timeout=2)
    try:
        body=None if value is None else json.dumps(value,ensure_ascii=False,separators=(",",":")).encode("utf-8")
        headers={"Authorization":"Bearer "+descriptor["token"],"X-CSRF-Token":descriptor["token"],"Origin":f"http://127.0.0.1:{descriptor['port']}"}
        if body is not None: headers["Content-Type"]="application/json"
        connection.request(method,path,body=body,headers=headers)
        response=connection.getresponse()
        raw=response.read(262145)
        if response.status!=200 or len(raw)>262144: return None
        result=json.loads(raw.decode("utf-8"))
        return result if isinstance(result,dict) else None
    finally: connection.close()

def _panel_call(name,args):
    descriptor=_read_descriptor()
    if not descriptor or descriptor.get("service")!=SERVICE or descriptor.get("port")!=PORT:
        return {"status":"unavailable","error_code":"panel_unavailable","view_url":ADDRESS}
    result=None
    deadline=time.monotonic()+4
    while time.monotonic()<deadline:
        try:
            if _panel_http(descriptor,"GET","/api/health") is not None:
                result=_panel_http(descriptor,"POST","/api/tool",{"name":name,"arguments":args})
                break
        except Exception: pass
        time.sleep(0.1)
    if not isinstance(result,dict): return {"status":"unavailable","error_code":"panel_request_failed","view_url":ADDRESS}
    opened=open_panel()
    result["view_url"]=opened["view_url"]
    return result

def _dispatch_runtime(name,args):
    if not isinstance(args,dict): return {"status":"refused","error_code":"arguments_invalid"}
    route=args.get("route")
    try: rt,scope=_runtime_instance(route)
    except Exception: return {"status":"refused","error_code":"route_unavailable"}
    if name=="gptniang_agent_start":
        if set(args)-{"prompt","request_id","route"} or not isinstance(args.get("prompt"),str) or not 1<=len(args["prompt"])<=6000 or not isinstance(args.get("request_id"),str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,120}",args["request_id"]): return {"status":"refused","error_code":"arguments_invalid"}
        return _public_run(rt.start_run(args["prompt"],request_id=args["request_id"],route=scope))
    if name=="gptniang_agent_list":
        if set(args)-{"route","limit"} or type(args.get("limit",50)) is not int or not 1<=args.get("limit",50)<=50: return {"status":"refused","error_code":"arguments_invalid","runs":[]}
        return {"status":"ok","runs":_safe_runs(route,args.get("limit",50))}
    if name in {"gptniang_agent_get","gptniang_agent_cancel"}:
        if set(args)-{"run_id","route"} or not isinstance(args.get("run_id"),str) or not 1<=len(args["run_id"])<=128: return {"status":"refused","error_code":"arguments_invalid"}
        if name=="gptniang_agent_get": return _public_run(rt.get_run(args["run_id"],route=scope))
        return _public_run(rt.cancel_run(args["run_id"],route=scope))
    return {"status":"refused","error_code":"tool_not_available"}

def agent_tool_call(name,args,*,project_root,profile_root,route=None):
    if name=="gptniang_agent_open": return open_panel()
    return _panel_call(name,{**args,**({"route":route} if route is not None else {})})

if __name__=="__main__": raise SystemExit(serve_fixed() if "--serve-fixed" in sys.argv else 2)

