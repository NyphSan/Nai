"""Owner-invoked, isolated Bilibili QR authorization.

This module never imports or reads browser profiles, DSH state, or other companion
credentials. The QR flow uses a fresh temporary Edge profile on the official login
page; the only application HTTP request is the fixed Bilibili nav identity check.
Stored cookies are DPAPI protected for the current Windows user.

Runtime dependencies: Python 3.10+, Windows current-user DPAPI, Microsoft Edge,
and the ``websocket-client`` Python package (``python -m pip install websocket-client``).
From this directory, run ``python companion_bilibili_auth.py --path <private-file>
authorize --expected-mid <owner-mid>`` and type ``SCAN`` when prompted. A fresh Edge
profile opens only the official login page for at most 170 seconds. ``status`` and
``logout`` use the same ``--path``. Tests inject the QR flow, identity check, and
DPAPI boundary; they do not use a browser, network, or real credentials.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


SCHEMA = "nai-bilibili-auth-v1"
LOGIN_URL = "https://passport.bilibili.com/login"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
_ALLOWED_HTTP = {
    ("passport.bilibili.com", "/login"),
    ("api.bilibili.com", "/x/web-interface/nav"),
}
_MID = re.compile(r"^[1-9][0-9]{0,19}$")
_COOKIE_NAMES = ("SESSDATA", "bili_jct", "buvid3")
_COOKIE_DOMAIN = re.compile(r"^(?:\.?[a-z0-9-]+\.)*bilibili\.com$", re.I)
_FILE_MAGIC = b"NAI-BILI-DPAPI-V1\0"
_MAX_RESPONSE = 1024 * 1024
_QR_TTL_SECONDS = 170


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _validate_http_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except (TypeError, ValueError) as exc:
        raise ValueError("url_invalid") from exc
    if (parsed.scheme != "https" or parsed.username or parsed.password or port is not None
            or parsed.fragment or (parsed.hostname, parsed.path) not in _ALLOWED_HTTP):
        raise ValueError("host_not_allowed")


def _http_json(url: str, *, cookie: str = "") -> dict:
    """Read one allowlisted HTTPS JSON endpoint without following redirects."""
    _validate_http_url(url)
    headers = {"Accept": "application/json", "User-Agent": "nai-bilibili-auth/1"}
    if cookie:
        headers["Cookie"] = cookie
        headers["Referer"] = "https://www.bilibili.com/"
    opener = build_opener(_NoRedirect())
    try:
        with opener.open(Request(url, headers=headers), timeout=10) as response:
            raw = response.read(_MAX_RESPONSE + 1)
    except HTTPError as exc:
        # Never include response headers or request data in the public error.
        if 300 <= exc.code < 400:
            raise RuntimeError("bilibili_redirect_rejected") from None
        raise RuntimeError("bilibili_http_error") from None
    except (URLError, TimeoutError, OSError):
        raise RuntimeError("bilibili_network_error") from None
    if len(raw) > _MAX_RESPONSE:
        raise RuntimeError("bilibili_response_too_large")
    try:
        result = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError("bilibili_response_invalid") from None
    if not isinstance(result, dict):
        raise RuntimeError("bilibili_response_invalid")
    return result


def _account_from_nav(result: dict) -> dict | None:
    data = result.get("data")
    if (not isinstance(data, dict) or data.get("isLogin") is not True
            or not _MID.fullmatch(str(data.get("mid", "")))):
        return None
    return {"mid": str(data["mid"]), "name": str(data.get("uname", ""))[:128]}


def _cookie_header(cookies: dict) -> str:
    if not isinstance(cookies, dict):
        raise ValueError("cookies_invalid")
    parts = []
    for name in _COOKIE_NAMES:
        value = cookies.get(name)
        if value is None and name != "buvid3":
            raise ValueError("cookies_incomplete")
        if value is not None:
            if not isinstance(value, str) or not value or any(ch in value for ch in "\r\n;\0"):
                raise ValueError("cookies_invalid")
            parts.append(f"{name}={value}")
    return "; ".join(parts)


def _find_edge() -> str:
    candidates = [
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Edge/Application/msedge.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError("microsoft_edge_not_found")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _local_cdp_url(value: str, port: int) -> str:
    try:
        parsed = urlsplit(value)
        actual_port = parsed.port
    except (TypeError, ValueError) as exc:
        raise RuntimeError("edge_debug_endpoint_invalid") from exc
    if (parsed.scheme != "ws" or parsed.hostname not in ("127.0.0.1", "localhost")
            or actual_port != port or parsed.username or parsed.password
            or not re.fullmatch(r"/devtools/page/[A-Za-z0-9_-]+", parsed.path)
            or parsed.query or parsed.fragment):
        raise RuntimeError("edge_debug_endpoint_invalid")
    return value


def _select_login_target(targets, port: int) -> str:
    """Select exactly one visible page target at the fixed first-party login URL."""
    if not isinstance(targets, list):
        raise RuntimeError("edge_login_target_invalid")
    matches = []
    for target in targets:
        if not isinstance(target, dict) or target.get("type") != "page":
            continue
        try:
            page_url = urlsplit(str(target.get("url", "")))
        except ValueError:
            continue
        if (page_url.scheme == "https" and page_url.hostname == "passport.bilibili.com"
                and page_url.path == "/login" and not page_url.username and not page_url.password):
            ws_url = _local_cdp_url(str(target.get("webSocketDebuggerUrl", "")), port)
            matches.append(ws_url)
    if len(matches) != 1:
        raise RuntimeError("edge_login_target_ambiguous")
    return matches[0]


def _wait_for_login_target(opener, port: int, deadline: float, process, *,
                           monotonic=time.monotonic, sleep=time.sleep) -> str:
    """Wait within Edge's startup deadline until exactly one official page target exists."""
    endpoint = f"http://127.0.0.1:{port}/json/list"
    while monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("isolated_edge_exited")
        try:
            with opener.open(endpoint, timeout=2) as response:
                targets = json.loads(response.read(1024 * 1024 + 1))
            return _select_login_target(targets, port)
        except RuntimeError as exc:
            if str(exc) != "edge_login_target_ambiguous":
                raise
        except Exception:
            # Edge may expose the endpoint before its first page target is registered.
            pass
        sleep(min(0.25, max(0, deadline - monotonic())))
    raise RuntimeError("edge_login_target_start_timeout")


def _cdp_call(ws, method: str, params: dict | None = None) -> dict:
    call_id = 1
    ws.send(json.dumps({"id": call_id, "method": method, "params": params or {}}))
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        message = json.loads(ws.recv())
        if message.get("id") != call_id:
            continue
        if message.get("error"):
            raise RuntimeError("edge_debug_command_failed")
        result = message.get("result", {})
        return result if isinstance(result, dict) else {}
    raise RuntimeError("edge_debug_timeout")


def _isolated_edge_qr_login(*, timeout: int = _QR_TTL_SECONDS) -> dict:
    """Show the official login page in a fresh Edge profile and read only its cookies."""
    if os.name != "nt":
        raise RuntimeError("windows_required_for_dpapi_and_edge")
    try:
        import websocket  # websocket-client; deliberately no fallback to browser profiles
    except ImportError as exc:
        raise RuntimeError("websocket_client_required") from exc

    edge = _find_edge()
    profile = tempfile.mkdtemp(prefix="nai-bili-qr-")
    port = _free_port()
    process = None
    ws = None
    try:
        process = subprocess.Popen(
            [edge, "--no-first-run", "--no-default-browser-check", "--disable-sync",
             f"--remote-debugging-port={port}", f"--user-data-dir={profile}", LOGIN_URL],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        deadline = time.monotonic() + 20
        opener = build_opener(_NoRedirect())
        version = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("isolated_edge_exited")
            try:
                with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=1) as response:
                    version = json.loads(response.read(65537))
                break
            except Exception:
                time.sleep(0.25)
        if not isinstance(version, dict):
            raise RuntimeError("edge_debug_start_timeout")
        # /json/version exposes the browser-level socket, which cannot receive Page or
        # Runtime commands. Wait for the unique official page target under the same
        # startup deadline, then suppress Origin as required by local Edge DevTools.
        page_ws_url = _wait_for_login_target(opener, port, deadline, process)
        ws = websocket.create_connection(page_ws_url, timeout=8, suppress_origin=True)
        _cdp_call(ws, "Network.enable")
        _cdp_call(ws, "Page.enable")
        # Require the exact first-party page; never drive a redirect to another host.
        page = _cdp_call(ws, "Runtime.evaluate", {"expression": "location.href", "returnByValue": True})
        current_url = page.get("result", {}).get("value", "")
        parsed = urlsplit(current_url)
        if parsed.scheme != "https" or parsed.hostname != "passport.bilibili.com":
            raise RuntimeError("login_page_host_rejected")

        expires = time.monotonic() + timeout
        while time.monotonic() < expires:
            all_cookies = _cdp_call(ws, "Network.getAllCookies").get("cookies", [])
            cookies = {}
            if isinstance(all_cookies, list):
                for item in all_cookies:
                    if not isinstance(item, dict):
                        continue
                    name = item.get("name")
                    domain = str(item.get("domain", "")).lstrip(".")
                    if name in _COOKIE_NAMES and _COOKIE_DOMAIN.fullmatch(domain):
                        cookies[name] = item.get("value")
            if cookies.get("SESSDATA") and cookies.get("bili_jct"):
                return cookies
            if process.poll() is not None:
                raise RuntimeError("isolated_edge_exited")
            time.sleep(1)
        raise RuntimeError("qr_login_expired_or_unconfirmed")
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        shutil.rmtree(profile, ignore_errors=True)


def _dpapi_transform(payload: bytes, *, decrypt: bool) -> bytes:
    """Protect or unprotect using CryptProtectData for the current Windows user."""
    if os.name != "nt":
        raise RuntimeError("windows_dpapi_required")

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    source_buffer = ctypes.create_string_buffer(payload)
    source = DATA_BLOB(len(payload), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_byte)))
    output = DATA_BLOB()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if decrypt:
        ok = crypt32.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 0, ctypes.byref(output))
    else:
        ok = crypt32.CryptProtectData(ctypes.byref(source), "NAI Bilibili companion", None, None, None, 0, ctypes.byref(output))
    if not ok:
        raise RuntimeError("windows_dpapi_failed") from None
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        kernel32.LocalFree(output.pbData)


def _protect(payload: bytes) -> bytes:
    return _dpapi_transform(payload, decrypt=False)


def _unprotect(payload: bytes) -> bytes:
    return _dpapi_transform(payload, decrypt=True)


def _write_credentials(path: str | os.PathLike, cookies: dict, account: dict, *, protector=_protect) -> dict:
    token = {
        "schema": SCHEMA,
        "mid": str(account["mid"]),
        "name": str(account.get("name", ""))[:128],
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "cookies": {name: cookies[name] for name in _COOKIE_NAMES if name in cookies},
    }
    clear = json.dumps(token, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    encrypted = _FILE_MAGIC + protector(clear)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, target)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
    return {"configured": True, "mid": token["mid"], "name": token["name"], "saved_at": token["saved_at"]}


def _read_credentials(path: str | os.PathLike, *, unprotector=_unprotect) -> dict | None:
    try:
        encrypted = Path(path).read_bytes()
    except FileNotFoundError:
        return None
    if not encrypted.startswith(_FILE_MAGIC) or len(encrypted) <= len(_FILE_MAGIC):
        raise RuntimeError("credential_file_invalid")
    try:
        value = json.loads(unprotector(encrypted[len(_FILE_MAGIC):]))
    except Exception:
        raise RuntimeError("credential_file_unavailable") from None
    if (not isinstance(value, dict) or value.get("schema") != SCHEMA
            or not _MID.fullmatch(str(value.get("mid", "")))
            or not isinstance(value.get("cookies"), dict)):
        raise RuntimeError("credential_file_invalid")
    return value


def authorize_bilibili(path: str | os.PathLike, expected_mid: str, *, confirm: bool = False,
                       qr_login=None, nav_request=None, protector=_protect) -> dict:
    """Explicitly authorize one expected owner account; no authorization occurs unless confirm=True.

    ``qr_login`` and ``nav_request`` are injection seams for isolated tests. Production callers
    should omit them. Returned metadata contains no cookie values.
    """
    if confirm is not True:
        raise PermissionError("explicit_owner_confirmation_required")
    expected_mid = str(expected_mid).strip()
    if not _MID.fullmatch(expected_mid):
        raise ValueError("expected_mid_invalid")
    obtain = qr_login or _isolated_edge_qr_login
    request_nav = nav_request or (lambda cookie: _http_json(NAV_URL, cookie=cookie))
    cookies = obtain()
    cookie = _cookie_header(cookies)
    account = _account_from_nav(request_nav(cookie))
    if account is None:
        raise RuntimeError("bilibili_account_not_authenticated")
    if account["mid"] != expected_mid:
        raise ValueError("bilibili_mid_mismatch")
    return _write_credentials(path, cookies, account, protector=protector)


def load_bili_cookie(path: str | os.PathLike, *, unprotector=_unprotect) -> str:
    """Return the stored ``Cookie`` header for an explicitly authorized Bilibili HTTP caller.

    Caller contract: send only to ``https://api.bilibili.com`` over TLS; never log, persist,
    display, or forward the returned string. Raises ``FileNotFoundError`` when not authorized.
    """
    record = _read_credentials(path, unprotector=unprotector)
    if record is None:
        raise FileNotFoundError("bilibili_authorization_missing")
    return _cookie_header(record["cookies"])


def read_bili_auth_status(path: str | os.PathLike, *, unprotector=_unprotect) -> dict:
    """Read nonsecret authorization metadata. Does not return any cookie value."""
    record = _read_credentials(path, unprotector=unprotector)
    if record is None:
        return {"configured": False}
    return {"configured": True, "mid": record["mid"], "name": record.get("name", ""),
            "saved_at": record.get("saved_at", "")}


def logout_bilibili(path: str | os.PathLike) -> dict:
    """Delete this module's one encrypted credential file; never reports its contents."""
    try:
        Path(path).unlink()
        return {"configured": False, "removed": True}
    except FileNotFoundError:
        return {"configured": False, "removed": False}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Owner-controlled independent Bilibili authorization")
    parser.add_argument("--path", required=True, help="Path for this account's DPAPI-protected credential file")
    commands = parser.add_subparsers(dest="command", required=True)
    authorize = commands.add_parser("authorize", help="Open a fresh official Bilibili QR login window")
    authorize.add_argument("--expected-mid", required=True)
    commands.add_parser("status", help="Show nonsecret authorization status")
    commands.add_parser("logout", help="Remove this authorization")
    args = parser.parse_args(argv)
    try:
        if args.command == "authorize":
            print("A separate Edge profile will open bilibili.com/login. No saved browser session is used.")
            if input("To authorize this Bilibili account, type SCAN: ").strip() != "SCAN":
                print("Authorization not started.")
                return 2
            result = authorize_bilibili(args.path, args.expected_mid, confirm=True)
        elif args.command == "status":
            result = read_bili_auth_status(args.path)
        else:
            result = logout_bilibili(args.path)
    except Exception as exc:
        # Emit stable code-style errors only; never print exception details from cookie or HTTP data.
        message = str(exc)
        print(message if re.fullmatch(r"[a-z0-9_]+", message) else "bilibili_authorization_failed")
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
