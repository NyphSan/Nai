"""Authenticated, bounded, read-only Bilibili metadata and timed subtitle reader.

The caller supplies the account cookie and may inject a transport for isolated
tests. Cookies are used only for the official API host; subtitle CDN requests
never receive them. This module does not persist credentials or responses.
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


_API_HOST = "api.bilibili.com"
_CDN_HOSTS = frozenset({
    "aisubtitle.hdslb.com",
    "i0.hdslb.com",
    "i1.hdslb.com",
    "i2.hdslb.com",
    "i3.hdslb.com",
})
_MIXIN_TABLE = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)
_BVID = re.compile(r"^BV[0-9A-Za-z]{10}$")
_MAX_QUERY_CHARS = 100
_MAX_CANDIDATES = 20
_MAX_API_BYTES = 1_000_000
_MAX_SUBTITLE_BYTES = 2_000_000
_MAX_CUES = 4000


class BilibiliReadError(Exception):
    """A bounded read failure with a stable, non-sensitive machine code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _urllib_transport(url, *, headers, timeout, max_bytes, allow_redirects):
    """Default bounded HTTP transport; redirects are deliberately disabled."""
    if allow_redirects:
        raise ValueError("redirects_not_supported")
    opener = build_opener(_NoRedirect())
    request = Request(url, headers=headers, method="GET")
    try:
        response = opener.open(request, timeout=timeout)
    except HTTPError as exc:
        if 300 <= exc.code < 400:
            raise BilibiliReadError("redirect_rejected") from None
        raise BilibiliReadError("http_error") from None
    except (URLError, TimeoutError, OSError):
        raise BilibiliReadError("network_error") from None
    with response:
        if 300 <= response.status < 400:
            raise BilibiliReadError("redirect_rejected")
        if response.status < 200 or response.status >= 300:
            raise BilibiliReadError("http_error")
        body = response.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise BilibiliReadError("response_too_large")
    return body


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number >= 0 else None


def _duration_seconds(value):
    if not isinstance(value, str):
        return None
    try:
        parts = [int(item) for item in value.split(":")]
    except ValueError:
        return None
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return None


class BilibiliReader:
    """Authenticated metadata search plus a callable timed-subtitle provider."""

    def __init__(self, cookie: str, transport=None):
        if not isinstance(cookie, str) or not cookie.strip() or "\r" in cookie or "\n" in cookie:
            raise ValueError("cookie_invalid")
        self._cookie = cookie.strip()
        self._transport = transport or _urllib_transport
        self._wbi_mixin = None

    @staticmethod
    def _validate_url(url: str, *, cdn: bool = False):
        if not isinstance(url, str) or len(url) > 8192:
            raise BilibiliReadError("url_invalid")
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            raise BilibiliReadError("url_invalid") from None
        host = parsed.hostname or ""
        allowed = host in _CDN_HOSTS if cdn else host == _API_HOST
        if (parsed.scheme != "https" or not allowed or parsed.username is not None
                or parsed.password is not None or port not in (None, 443)
                or parsed.fragment):
            raise BilibiliReadError("host_not_allowed")
        return parsed

    def _request_bytes(self, url: str, *, authenticated: bool, max_bytes: int):
        self._validate_url(url, cdn=not authenticated)
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/json,text/plain,*/*",
        }
        if authenticated:
            headers["Referer"] = "https://www.bilibili.com/"
            headers["Cookie"] = self._cookie
        try:
            result = self._transport(
                url,
                headers=headers,
                timeout=8.0,
                max_bytes=max_bytes,
                allow_redirects=False,
            )
        except BilibiliReadError:
            raise
        except Exception:
            raise BilibiliReadError("transport_error") from None
        if isinstance(result, bytes):
            body = result
        elif isinstance(result, bytearray):
            body = bytes(result)
        elif isinstance(result, str):
            body = result.encode("utf-8")
        else:
            raise BilibiliReadError("response_invalid")
        if len(body) > max_bytes:
            raise BilibiliReadError("response_too_large")
        return body

    def _json(self, url: str, *, authenticated=True):
        raw = self._request_bytes(
            url, authenticated=authenticated,
            max_bytes=_MAX_API_BYTES if authenticated else _MAX_SUBTITLE_BYTES,
        )
        try:
            data = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise BilibiliReadError("json_invalid") from None
        if not isinstance(data, dict):
            raise BilibiliReadError("response_invalid")
        return data

    @staticmethod
    def _api_url(path: str, params=None):
        if not path.startswith("/") or ".." in path:
            raise BilibiliReadError("endpoint_invalid")
        query = urlencode(params or {}, doseq=True)
        return f"https://{_API_HOST}{path}" + (f"?{query}" if query else "")

    @staticmethod
    def _wbi_key(url):
        path = urlsplit(url).path
        name = path.rsplit("/", 1)[-1]
        return name.rsplit(".", 1)[0] if "." in name else name

    def _ensure_authenticated(self):
        if self._wbi_mixin is not None:
            return self._wbi_mixin
        nav = self._json(self._api_url("/x/web-interface/nav"))
        data = nav.get("data")
        if nav.get("code") != 0 or not isinstance(data, dict):
            raise BilibiliReadError("auth_check_failed")
        if not data.get("isLogin"):
            raise BilibiliReadError("authentication_required")
        images = data.get("wbi_img")
        if not isinstance(images, dict):
            raise BilibiliReadError("wbi_unavailable")
        img = self._wbi_key(images.get("img_url", ""))
        sub = self._wbi_key(images.get("sub_url", ""))
        raw = img + sub
        if len(raw) < max(_MIXIN_TABLE) + 1:
            raise BilibiliReadError("wbi_unavailable")
        self._wbi_mixin = "".join(raw[index] for index in _MIXIN_TABLE)[:32]
        return self._wbi_mixin

    @staticmethod
    def _clean_wbi(value):
        return str(value).replace("!", "").replace("'", "").replace("(", "").replace(")", "").replace("*", "")

    def _signed_url(self, path, params):
        mixin = self._ensure_authenticated()
        values = dict(params)
        values["wts"] = int(time.time())
        query = "&".join(
            f"{quote(str(key), safe='~')}={quote(self._clean_wbi(values[key]), safe='~')}"
            for key in sorted(values)
        )
        signature = hashlib.md5((query + mixin).encode("utf-8")).hexdigest()
        return f"https://{_API_HOST}{path}?{query}&w_rid={signature}"

    def search(self, query: str) -> dict:
        """Return a bounded list of metadata-only search candidates."""
        if not isinstance(query, str):
            raise BilibiliReadError("query_invalid")
        query = query.strip()
        if not query or len(query) > _MAX_QUERY_CHARS or any(ord(ch) < 32 for ch in query):
            raise BilibiliReadError("query_invalid")
        url = self._signed_url("/x/web-interface/wbi/search/type", {
            "search_type": "video", "keyword": query, "order": "click",
            "page": 1, "page_size": _MAX_CANDIDATES,
        })
        result = self._json(url)
        if result.get("code") != 0:
            raise BilibiliReadError("search_failed")
        data = result.get("data")
        items = data.get("result", []) if isinstance(data, dict) else []
        if not isinstance(items, list):
            raise BilibiliReadError("search_response_invalid")
        candidates = []
        seen = set()
        for item in items[:_MAX_CANDIDATES]:
            if not isinstance(item, dict):
                continue
            bvid = item.get("bvid")
            if not isinstance(bvid, str) or not _BVID.fullmatch(bvid) or bvid in seen:
                continue
            seen.add(bvid)
            title = html.unescape(re.sub(r"<[^>]*>", "", str(item.get("title", ""))))
            candidates.append({
                "url": f"https://www.bilibili.com/video/{bvid}",
                "title": title[:300],
            })
        return {"status": "ok", "candidates": candidates}

    def __call__(self, bvid: str, part: int) -> dict:
        """Fetch timed cues for exactly one BV and part, or raise a coded error."""
        if not isinstance(bvid, str) or not _BVID.fullmatch(bvid):
            raise BilibiliReadError("bvid_invalid")
        if type(part) is not int or part < 1 or part > 10000:
            raise BilibiliReadError("part_invalid")
        self._ensure_authenticated()
        view = self._json(self._api_url("/x/web-interface/view", {"bvid": bvid}))
        if view.get("code") != 0 or not isinstance(view.get("data"), dict):
            raise BilibiliReadError("video_unavailable")
        video = view["data"]
        pages = video.get("pages")
        if not isinstance(pages, list):
            raise BilibiliReadError("part_unavailable")
        page_info = next((row for row in pages if isinstance(row, dict) and row.get("page") == part), None)
        if page_info is None or type(page_info.get("cid")) is not int or page_info["cid"] <= 0:
            raise BilibiliReadError("part_unavailable")
        cid = page_info["cid"]
        player = self._json(self._signed_url("/x/player/wbi/v2", {"bvid": bvid, "cid": cid}))
        if player.get("code") != 0:
            raise BilibiliReadError("subtitle_lookup_failed")
        subs = ((player.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
        if not isinstance(subs, list):
            raise BilibiliReadError("subtitle_response_invalid")
        if not subs:
            ext = quote(json.dumps({"video_type": 1}, separators=(",", ":")))
            fallback = self._json(self._api_url("/x/v2/subtitle/web/view") +
                f"?oid={video.get('aid', '')}&pid={video.get('aid', '')}&context_ext={ext}"
                "&type=1&cur_production_type=0&preferred_language=ai-zh&playlist_switch=0")
            if fallback.get("code") == 0:
                subs = (((fallback.get("data") or {}).get("subtitle") or {}).get("subtitles") or [])
        if not isinstance(subs, list) or not subs:
            raise BilibiliReadError("subtitle_unavailable")
        selected = next((row for row in subs if isinstance(row, dict) and row.get("lan") == "ai-zh"), None)
        selected = selected or next((row for row in subs if isinstance(row, dict) and row.get("lan") == "zh-CN"), None)
        selected = selected or next((row for row in subs if isinstance(row, dict)
                                     and str(row.get("lan", "")).startswith("zh")), None)
        selected = selected or next((row for row in subs if isinstance(row, dict)), None)
        if selected is None:
            raise BilibiliReadError("subtitle_unavailable")
        subtitle_url = selected.get("subtitle_url")
        if not isinstance(subtitle_url, str) or not subtitle_url:
            raise BilibiliReadError("subtitle_url_invalid")
        if subtitle_url.startswith("//"):
            subtitle_url = "https:" + subtitle_url
        self._validate_url(subtitle_url, cdn=True)
        payload = self._json(subtitle_url, authenticated=False)
        body = payload.get("body")
        if not isinstance(body, list) or not body:
            raise BilibiliReadError("subtitle_unavailable")
        if len(body) > _MAX_CUES:
            body = body[:_MAX_CUES]
        cues = []
        for row in body:
            if not isinstance(row, dict):
                continue
            start, end = _number(row.get("from")), _number(row.get("to"))
            text = row.get("content")
            if start is None or end is None or end <= start or not isinstance(text, str) or not text.strip():
                continue
            cues.append({"start": start, "end": end, "text": text.strip()[:2000]})
        if not cues:
            raise BilibiliReadError("subtitle_unavailable")
        return {"bvid": bvid, "part": part, "cues": cues}
