"""Manage Bilibili authorization for the bound owner profile."""
from pathlib import Path
import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import threading

from admin_config import ConfigError, atomic_write, digest, read, scoped, transaction_lock


CREDENTIALS = "bilibili-owner.dpapi"
PENDING = {}
LOCK = threading.Lock()


def credential_path(profile, value):
    if not isinstance(value, str) or not value.strip():
        return None
    path = profile / value
    if not path.is_relative_to(profile) or path.resolve() != path or path.is_symlink():
        return None
    return path


def credential_fingerprint(path):
    if not path.exists():
        return "missing"
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 65_536:
        raise ConfigError("bilibili_binding_path_unavailable",409)
    return hashlib.sha256(path.read_bytes()).digest()


def install_binding(project, profile, scope, config_file, before, candidate, target, *, previous_credential=None):
    with transaction_lock(project,profile,scope):
        latest = read(config_file)
        if latest.get("thread_id") != scope["session"] or digest(latest.get("heartbeat_bili_auth_file")) != before:
            raise ConfigError("bilibili_binding_changed",409)
        if target.is_symlink() or target.resolve() != target:
            raise ConfigError("bilibili_binding_changed",409)
        if previous_credential is not None and credential_fingerprint(target) != previous_credential:
            raise ConfigError("bilibili_binding_changed",409)
        previous = target.read_bytes() if target.is_file() else None
        os.replace(candidate,target)
        try:
            if not latest.get("heartbeat_bili_auth_file"):
                atomic_write(config_file,{**latest,"heartbeat_bili_auth_file":target.relative_to(profile).as_posix()})
        except OSError:
            if previous is None:
                target.unlink(missing_ok=True)
            else:
                candidate.write_bytes(previous)
                os.replace(candidate,target)
            raise


def modules(project):
    runtime = str(project / "tools/companion-runtime")
    if runtime not in sys.path:
        sys.path.append(runtime)
    from companion_bilibili_auth import authorize_bilibili, read_bili_auth_status
    return authorize_bilibili, read_bili_auth_status


def bilibili(project, profile, payload=None):
    _, scope = scoped(project, profile, "owner")
    config_file = profile / "config.json"
    conf = read(config_file)
    if conf.get("thread_id") != scope["session"]:
        raise ConfigError("scope_binding_invalid", 503)

    def public_status():
        current = read(config_file)
        state = dict(PENDING.get(profile,{"state":"idle"}))
        bound_path = credential_path(profile,current.get("heartbeat_bili_auth_file"))
        try:
            metadata = modules(project)[1](bound_path) if bound_path else {}
        except (OSError, ValueError, RuntimeError):
            metadata = {}
        configured = metadata.get("configured") is True
        if configured and state.get("state") == "idle":
            state["state"] = "bound"
        if not configured and state.get("state") == "bound":
            state={"state":"failed","reason":"bilibili_credential_readback_failed"}
        body = {"configured":configured, **state}
        if configured:
            body["account"] = {"mid":metadata["mid"],"name":metadata["name"],"verified_at":metadata["saved_at"]}
        return body

    if payload is None:
        with LOCK:
            return public_status()
    expected = payload.get("expected_mid")
    if set(payload) != {"expected_mid"} or not isinstance(expected,str) or not re.fullmatch(r"[1-9][0-9]{0,19}",expected):
        raise ConfigError("invalid_bilibili_uid")
    if (profile/".companion-runtime-test-profile").exists():
        raise ConfigError("fixture_external_authorization_disabled",409)
    target = credential_path(profile,conf.get("heartbeat_bili_auth_file") or CREDENTIALS)
    if target is None or not target.parent.is_dir():
        raise ConfigError("bilibili_binding_path_unavailable",409)
    before = digest(conf.get("heartbeat_bili_auth_file"))
    previous_credential = credential_fingerprint(target)

    def authorize():
        result = {"state":"bound"}
        try:
            # Authorize to a dedicated encrypted file first. Install it only if the prior binding still matches.
            with tempfile.TemporaryDirectory(prefix=".nai-bili-", dir=profile) as temp:
                candidate = Path(temp)/"account.dpapi"
                modules(project)[0](candidate, expected, confirm=True)
                install_binding(project,profile,scope,config_file,before,candidate,target,
                                previous_credential=previous_credential)
        except Exception as error:
            reason = str(error)
            result = {"state":"failed","reason":reason if reason in {"bilibili_binding_changed","qr_login_expired_or_unconfirmed",
                      "bilibili_mid_mismatch","bilibili_account_not_authenticated","edge_not_found"} else "bilibili_authorization_failed"}
        with LOCK:
            PENDING[profile]=result

    with LOCK:
        if PENDING.get(profile,{}).get("state") == "authorizing":
            raise ConfigError("bilibili_authorization_in_progress",409)
        PENDING[profile]={"state":"authorizing"}
        threading.Thread(target=authorize,daemon=True,name="bilibili-owner-authorization").start()
        return public_status()


def _surfcore_self(state):
    """Read the explicitly selected SurfCore persona source, never the owner's session."""
    conf = read(state / "bili.config.json")
    raw = read(state / "bili" / "credentials.json")
    expected = str((conf.get("self") or {}).get("mid") or "")
    if not re.fullmatch(r"[1-9][0-9]{0,19}",expected) or raw.get("mid") and str(raw["mid"]) != expected:
        raise ValueError("dsh_self_binding_mismatch")
    cookies = {name:raw[key] for name,key in (("SESSDATA","sessdata"),("bili_jct","bili_jct"),("buvid3","buvid3")) if raw.get(key)}
    return expected,cookies


def import_surfcore_self(project, profile, state, *, apply=False):
    """Local operator path. Never send a cookie anywhere except the existing Bilibili reader."""
    _, scope = scoped(project,profile,"owner")
    file = profile / "config.json"
    config = read(file)
    if config.get("thread_id") != scope["session"]:
        raise ConfigError("scope_binding_invalid",503)
    target = credential_path(profile,config.get("heartbeat_bili_auth_file") or CREDENTIALS)
    if target is None or not target.parent.is_dir():
        raise ConfigError("bilibili_binding_path_unavailable",409)
    modules(project)
    from companion_bilibili_auth import NAV_URL, _account_from_nav, _cookie_header, _http_json, _write_credentials, load_bili_cookie, read_bili_auth_status
    from companion_bilibili_read import BilibiliReader, BilibiliReadError

    expected,cookies = _surfcore_self(state)
    previous_credential = credential_fingerprint(target)
    existing = read_bili_auth_status(target)
    if existing.get("configured") and existing.get("mid") != expected:
        raise ValueError("nai_existing_account_differs")
    cookie = _cookie_header(cookies)
    response = _http_json(NAV_URL,cookie=cookie)
    account = _account_from_nav(response) if response.get("code") == 0 else None
    if account is None:
        return {"status":"unavailable","reason":"dsh_session_not_logged_in",
                "nav_code":response.get("code") if type(response.get("code")) is int else None}
    if account["mid"] != expected:
        raise ValueError("dsh_self_binding_mismatch")

    if apply:
        before = digest(config.get("heartbeat_bili_auth_file"))
        with tempfile.TemporaryDirectory(prefix=".nai-bili-",dir=profile) as temp:
            candidate = Path(temp) / "account.dpapi"
            _write_credentials(candidate,cookies,account)
            if read_bili_auth_status(candidate).get("mid") != expected or load_bili_cookie(candidate) != cookie:
                raise RuntimeError("bilibili_credential_readback_failed")
            install_binding(project,profile,scope,file,before,candidate,target,previous_credential=previous_credential)
        cookie = load_bili_cookie(target)
    try:
        result = BilibiliReader(cookie).search("自然风光")
        count = len(result.get("candidates",[]))
        verification = {"status":"ok" if count else "empty","candidate_count":count}
    except BilibiliReadError as err:
        verification = {"status":"unavailable","reason":err.code}
    return {"status":"bound" if apply else "verified","account":account,"content_read":verification}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify and import the local SurfCore persona's Bilibili session")
    parser.add_argument("--apply",action="store_true",help="Write the verified session in the local Nai profile")
    args = parser.parse_args()
    project = Path(__file__).resolve().parents[2]
    profile = project / "outputs/2026-10-27-gpt-companion-roadmap/runtime-data"
    try:
        result = import_surfcore_self(project,profile,Path.home()/".dsh"/"surfcore",apply=args.apply)
    except Exception as exc:
        safe = {"dsh_self_binding_mismatch","nai_existing_account_differs","bilibili_credential_readback_failed",
                "cookies_invalid","cookies_incomplete","config_store_unavailable","bilibili_binding_changed"}
        reason = str(exc) if str(exc) in safe else "dsh_session_import_unavailable"
        result = {"status":"unavailable","reason":reason}
    print(json.dumps(result,ensure_ascii=False))
    raise SystemExit(0 if result["status"] in {"verified","bound"} else 2)
