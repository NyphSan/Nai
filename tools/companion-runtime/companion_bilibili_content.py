"""Bounded, injectable Bilibili subtitle adapter. It performs no network I/O."""

from __future__ import annotations

import math
import re
from urllib.parse import urlsplit

from companion_bilibili_read import BilibiliReadError


_VIDEO_PATH = re.compile(r"^/video/(BV[0-9A-Za-z]{10})/?$")
_MAX_CUES = 2000
_MAX_CUE_TEXT = 2000
_MAX_CONTENT_CHARS = 1600


def parse_bilibili_video_url(url: str) -> tuple[str, int, str]:
    """Accept only the public canonical video URL and its optional single p value."""
    if not isinstance(url, str) or not url or any(ord(ch) < 0x20 for ch in url):
        raise ValueError("url_invalid")
    try:
        parsed = urlsplit(url)
        # Accessing .port also rejects malformed port syntax; netloc equality rejects
        # credentials, explicit ports, alternate hosts, and host casing variants.
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("url_invalid") from exc
    if (parsed.scheme != "https" or parsed.netloc != "www.bilibili.com"
            or parsed.fragment):
        raise ValueError("url_not_allowed")
    match = _VIDEO_PATH.fullmatch(parsed.path)
    if not match:
        raise ValueError("video_path_invalid")
    part = 1
    if parsed.query:
        part_match = re.fullmatch(r"p=([1-9][0-9]*)", parsed.query)
        if not part_match:
            raise ValueError("query_not_allowed")
        value = part_match.group(1)
        if not value.isascii() or not value.isdecimal():
            raise ValueError("part_invalid")
        try:
            part = int(value)
        except ValueError as exc:
            raise ValueError("part_invalid") from exc
    bvid = match.group(1)
    canonical_url = f"https://www.bilibili.com/video/{bvid}"
    if part > 1:
        canonical_url += f"?p={part}"
    return bvid, part, canonical_url


def _failure(url: str, part: int, reason: str, status: str = "unavailable") -> dict:
    return {
        "status": status,
        "source": url,
        "content_kind": None,
        "truncated": False,
        "reason": reason,
        "links": [url],
        "coverage": None,
        "part": part,
    }


def _seconds(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def read_bilibili_video(url: str, *, provider=None) -> dict:
    """Read verified timed subtitle cues from an injected provider, never the network."""
    bvid, part, canonical_url = parse_bilibili_video_url(url)
    if provider is None:
        return _failure(canonical_url, part, "provider_unavailable")
    try:
        response = provider(bvid, part)
    except BilibiliReadError as error:
        code = error.code if re.fullmatch(r"[a-z0-9_]{1,50}", error.code) else "provider_error"
        return _failure(canonical_url, part, code)
    except Exception:
        return _failure(canonical_url, part, "provider_error")
    if not isinstance(response, dict):
        return _failure(canonical_url, part, "provider_response_invalid", "error")
    echoed_part = response.get("part")
    if (response.get("bvid") != bvid or type(echoed_part) is not int
            or echoed_part != part):
        return _failure(canonical_url, part, "source_mismatch", "error")
    if response.get("content_kind") not in (None, "timed_subtitles", "subtitle_cues"):
        return _failure(canonical_url, part, "non_subtitle_content")
    cues = response.get("cues")
    if not isinstance(cues, list):
        if "title" in response:
            return _failure(canonical_url, part, "title_only")
        if "summary" in response or "description" in response:
            return _failure(canonical_url, part, "summary_only")
        return _failure(canonical_url, part, "subtitle_track_missing")
    if not cues:
        return _failure(canonical_url, part, "subtitle_track_missing")

    content_lines = []
    valid_cues = []
    truncated = len(cues) > _MAX_CUES
    for cue in cues[:_MAX_CUES]:
        if not isinstance(cue, dict):
            return _failure(canonical_url, part, "subtitle_cue_invalid", "error")
        start, end, text = _seconds(cue.get("start")), _seconds(cue.get("end")), cue.get("text")
        if start is None or end is None or end <= start or not isinstance(text, str) or not text.strip():
            return _failure(canonical_url, part, "subtitle_cue_invalid", "error")
        text = text.strip()
        cue_text_truncated = False
        if len(text) > _MAX_CUE_TEXT:
            text = text[:_MAX_CUE_TEXT]
            truncated = True
            cue_text_truncated = True
        prefix = f"[{start:.3f}-{end:.3f}s] "
        remaining = _MAX_CONTENT_CHARS - sum(len(line) + 1 for line in content_lines)
        if content_lines:
            remaining += 1
        if len(prefix) > remaining:
            truncated = True
            break
        if len(prefix) + len(text) > remaining:
            text = text[:remaining - len(prefix)]
            truncated = True
            cue_text_truncated = True
            if not text:
                break
        valid_cues.append((start, end))
        content_lines.append(prefix + text)
        if cue_text_truncated:
            break

    if not valid_cues:
        return _failure(canonical_url, part, "subtitle_track_missing")
    provenance = {}
    digest = response.get("evidence_sha256")
    if (response.get("evidence_origin") == "owner_subtitle_file" and isinstance(digest, str)
            and re.fullmatch(r"[a-f0-9]{64}", digest)):
        provenance = {"evidence_origin": "owner_subtitle_file", "evidence_sha256": digest}
    return {
        "status": "ok",
        "source": canonical_url,
        "content_kind": "timed_subtitles",
        "content": "\n".join(content_lines),
        "truncated": truncated,
        "reason": "",
        "links": [canonical_url],
        "coverage": {"start": min(start for start, _ in valid_cues),
                     "end": max(end for _, end in valid_cues), "cue_count": len(valid_cues)},
        "part": part,
        **provenance,
    }

