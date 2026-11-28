"""Bounded offline media extraction for the QQ companion input cache.

Protocol: one JSON request on stdin and one JSON response on stdout. Diagnostics
are deliberately kept off stdout; callers should not forward exception text.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

MAX_INPUT = 25 * 1024 * 1024
MAX_OUTPUT = 10 * 1024 * 1024
MAX_TEXT = 6000
MAX_PIXELS = 20_000_000
MAX_SECONDS = 25.0
MAX_ZIP_MEMBERS = 2000
MAX_ZIP_MEMBER_SIZE = 8 * 1024 * 1024
MAX_ZIP_TOTAL_SIZE = 32 * 1024 * 1024
SCRIPT = Path(__file__).with_name("companion_speech_recognize.ps1")
PLAYLIST_SUFFIXES = {".m3u", ".m3u8", ".pls", ".ffconcat", ".concat"}


class SafeInputError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _no_symlink_components(path: Path, stop: Path) -> bool:
    """Reject symlinks from stop through path (including the endpoint)."""
    try:
        rel = path.relative_to(stop)
    except ValueError:
        return False
    current = stop
    if current.is_symlink():
        return False
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            return False
    return True


def _paths(req: dict[str, Any]) -> tuple[Path, Path, Path, Path]:
    root_raw = req.get("root")
    path_raw = req.get("path")
    out_raw = req.get("outdir")
    if not all(isinstance(x, str) and x for x in (root_raw, path_raw, out_raw)):
        raise SafeInputError("PATH_REQUIRED")
    root = Path(root_raw)
    if not root.is_absolute() or not root.exists() or not root.is_dir():
        raise SafeInputError("ROOT_INVALID")
    root = root.resolve(strict=True)
    stage = root / "staging" / "inbound-media"
    if not stage.exists() or not stage.is_dir() or not _no_symlink_components(stage, root):
        raise SafeInputError("CACHE_ROOT_INVALID")
    raw_path = Path(path_raw)
    raw_out = Path(out_raw)
    if not raw_path.is_absolute() or not raw_out.is_absolute():
        raise SafeInputError("PATH_NOT_ABSOLUTE")
    # Resolve only after proving the caller's lexical location remains in the cache.
    if not _within(raw_path, stage) or not _within(raw_out, stage):
        raise SafeInputError("PATH_OUTSIDE_CACHE")
    if not _no_symlink_components(raw_path, stage) or not _no_symlink_components(raw_out, stage):
        raise SafeInputError("PATH_SYMLINK")
    if not raw_path.is_file():
        raise SafeInputError("INPUT_MISSING")
    if raw_path.stat().st_size > MAX_INPUT:
        raise SafeInputError("INPUT_TOO_LARGE")
    key = raw_path.relative_to(stage).parts[0] if raw_path != stage else ""
    if not key or raw_out.relative_to(stage).parts[0] != key:
        raise SafeInputError("OUTPUT_SCOPE_MISMATCH")
    source = raw_path.resolve(strict=True)
    out = raw_out.resolve(strict=False)
    cache = (stage / key).resolve(strict=True)
    if not _within(source, cache) or not _within(out, cache):
        raise SafeInputError("PATH_OUTSIDE_SCOPE_CACHE")
    out.mkdir(parents=True, exist_ok=True)
    if not _no_symlink_components(out, stage):
        raise SafeInputError("PATH_SYMLINK")
    return root, stage, source, out


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0.05:
        raise SafeInputError("PROCESSING_TIMEOUT")
    return min(left, MAX_SECONDS)


def _run(argv: list[str], deadline: float, *, input_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            argv,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=_remaining(deadline),
            check=False,
            shell=False,
        )
    except FileNotFoundError:
        raise SafeInputError("TOOL_MISSING") from None
    except subprocess.TimeoutExpired:
        raise SafeInputError("PROCESSING_TIMEOUT") from None


def _ffprobe(path: Path, deadline: float) -> dict[str, Any]:
    result = _run([
        "ffprobe", "-protocol_whitelist", "file,pipe", "-v", "error",
        "-show_entries", "format=duration:stream=codec_type", "-of", "json", str(path),
    ], deadline)
    if result.returncode:
        raise SafeInputError("MEDIA_PROBE_FAILED")
    try:
        return json.loads(result.stdout.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        raise SafeInputError("MEDIA_PROBE_INVALID") from None


def _digest(path: Path) -> tuple[int, str]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(chunk)
            if size > MAX_OUTPUT:
                raise SafeInputError("OUTPUT_TOO_LARGE")
            h.update(chunk)
    return size, h.hexdigest()


def _base_status(status: str, code: str | None = None, **fields: Any) -> dict[str, Any]:
    response: dict[str, Any] = {"status": status}
    if code:
        response["code"] = code
    response.update(fields)
    return response


def extract_image(source: Path, out: Path) -> dict[str, Any]:
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ImportError:
        return _base_status("unavailable", "IMAGE_LIBRARY_MISSING")
    try:
        with Image.open(source) as im:
            fmt = (im.format or "").upper()
            if fmt not in {"PNG", "JPEG", "GIF", "WEBP", "BMP", "TIFF"}:
                return _base_status("unavailable", "IMAGE_FORMAT_UNSUPPORTED")
            width, height = im.size
            if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
                return _base_status("unavailable", "IMAGE_PIXEL_LIMIT")
            partial = fmt == "GIF" and getattr(im, "n_frames", 1) > 1
            im.seek(0)
            normalized = ImageOps.exif_transpose(im.copy()).convert("RGB" if fmt == "JPEG" else "RGBA")
            candidate = out / "image-normalized.png"
            normalized.save(candidate, format="PNG", optimize=True)
            if candidate.stat().st_size > MAX_OUTPUT:
                candidate.unlink(missing_ok=True)
                candidate = out / "image-normalized.jpg"
                rgb = normalized.convert("RGB")
                saved = False
                for quality in (90, 82, 74, 66, 58, 50):
                    rgb.save(candidate, format="JPEG", quality=quality, optimize=True)
                    if candidate.stat().st_size <= MAX_OUTPUT:
                        saved = True
                        break
                if not saved:
                    candidate.unlink(missing_ok=True)
                    return _base_status("unavailable", "IMAGE_OUTPUT_LIMIT")
            size, digest = _digest(candidate)
            response = _base_status("partial" if partial else "ready", "IMAGE_ANIMATED_FIRST_FRAME" if partial else None,
                                    path=str(candidate.resolve()), bytes=size, sha256=digest)
            if partial:
                response["partial"] = True
                response["summary"] = "仅处理GIF首帧"
            return response
    except SafeInputError as exc:
        return _base_status("unavailable", exc.code)
    except (OSError, ValueError, UnidentifiedImageError):
        return _base_status("unavailable", "IMAGE_DECODE_FAILED")


def _audio_wav(source: Path, out: Path, deadline: float, *, video: bool = False) -> tuple[Path, float]:
    if source.suffix.lower() in PLAYLIST_SUFFIXES:
        raise SafeInputError("PLAYLIST_REFUSED")
    info = _ffprobe(source, deadline)
    if video and not any(s.get("codec_type") == "video" for s in info.get("streams", [])):
        raise SafeInputError("VIDEO_STREAM_MISSING")
    if not any(s.get("codec_type") == "audio" for s in info.get("streams", [])):
        raise SafeInputError("AUDIO_STREAM_MISSING")
    try:
        duration = max(0.0, float(info.get("format", {}).get("duration", 0)))
    except (TypeError, ValueError):
        raise SafeInputError("MEDIA_DURATION_INVALID") from None
    wav = out / ("video-audio-60s.wav" if video else "audio-60s.wav")
    result = _run([
        "ffmpeg", "-nostdin", "-protocol_whitelist", "file,pipe", "-v", "error", "-y",
        "-i", str(source), "-map", "0:a:0", "-vn", "-af", "atrim=duration=60,apad=pad_dur=1",
        "-ac", "1", "-ar", "16000",
        "-c:a", "pcm_s16le", str(wav),
    ], deadline)
    if result.returncode or not wav.exists():
        raise SafeInputError("AUDIO_CODEC_UNAVAILABLE")
    if wav.stat().st_size > 25 * 1024 * 1024:
        wav.unlink(missing_ok=True)
        raise SafeInputError("AUDIO_WAV_TOO_LARGE")
    return wav, min(duration, 60.0)


def recognize(wav: Path, culture: str, deadline: float) -> dict[str, Any]:
    if culture not in {"zh-CN", "en-US"}:
        return _base_status("unavailable", "ASR_CULTURE_UNSUPPORTED", text="", culture=culture)
    if not SCRIPT.is_file():
        return _base_status("unavailable", "ASR_HELPER_MISSING", text="", culture=culture)
    ps = shutil.which("powershell.exe") or shutil.which("powershell")
    if not ps:
        return _base_status("unavailable", "ASR_RUNTIME_MISSING", text="", culture=culture)
    result = _run([ps, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                   "-File", str(SCRIPT), "-Path", str(wav), "-Culture", culture], deadline)
    if result.returncode:
        return _base_status("unavailable", "ASR_PROCESS_FAILED", text="", culture=culture)
    try:
        parsed = json.loads(result.stdout.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError):
        return _base_status("unavailable", "ASR_RESULT_INVALID", text="", culture=culture)
    text = parsed.get("text") if isinstance(parsed, dict) else None
    if not isinstance(text, str) or not text.strip():
        return _base_status("unavailable", parsed.get("code", "ASR_NO_MATCH"), text="", culture=culture,
                            engine="Windows-SAPI-offline")
    confidence = parsed.get("confidence")
    try:
        low_confidence = confidence is not None and float(confidence) < 0.55
    except (TypeError, ValueError):
        low_confidence = True
    if low_confidence:
        return _base_status("partial", text=text[:MAX_TEXT], confidence=confidence,
                            culture=culture, engine="Windows-SAPI-offline",
                            summary="低置信转写候选，可能有识别误差或遗漏")
    return _base_status("ready", text=text[:MAX_TEXT], confidence=confidence,
                        culture=culture, engine="Windows-SAPI-offline")


def extract_audio(source: Path, out: Path, culture: str, deadline: float) -> dict[str, Any]:
    try:
        wav, seconds = _audio_wav(source, out, deadline)
        result = recognize(wav, culture, deadline)
        result["seconds"] = seconds
        return result
    except SafeInputError as exc:
        return _base_status("unavailable", exc.code, text="", culture=culture,
                            engine="Windows-SAPI-offline")


def extract_video(source: Path, out: Path, culture: str, deadline: float) -> dict[str, Any]:
    if source.suffix.lower() in PLAYLIST_SUFFIXES:
        return _base_status("unavailable", "PLAYLIST_REFUSED", frames=[], audio={"status": "unavailable", "code": "PLAYLIST_REFUSED", "text": ""})
    try:
        info = _ffprobe(source, deadline)
        streams = info.get("streams", [])
        if not any(s.get("codec_type") == "video" for s in streams):
            return _base_status("unavailable", "VIDEO_STREAM_MISSING", frames=[], audio={"status": "unavailable", "code": "VIDEO_STREAM_MISSING", "text": ""})
        try:
            duration = max(0.0, float(info.get("format", {}).get("duration", 0)))
        except (TypeError, ValueError):
            return _base_status("unavailable", "MEDIA_DURATION_INVALID", frames=[], audio={"status": "unavailable", "code": "MEDIA_DURATION_INVALID", "text": ""})
        positions = sorted(set(min(max(0.0, duration * fraction), max(0.0, duration - .05)) for fraction in (0.0, .25, .5, .75)))
        frames = []
        for index, second in enumerate(positions[:4]):
            frame = out / f"frame-{index:02d}.jpg"
            cmd = ["ffmpeg", "-nostdin", "-protocol_whitelist", "file,pipe", "-v", "error", "-y",
                   "-ss", f"{second:.3f}", "-i", str(source), "-frames:v", "1", "-vf",
                   "scale=1280:1280:force_original_aspect_ratio=decrease", "-q:v", "3", str(frame)]
            result = _run(cmd, deadline)
            if result.returncode or not frame.exists() or frame.stat().st_size > MAX_OUTPUT:
                return _base_status("unavailable", "VIDEO_FRAME_DECODE_FAILED", duration=duration, frames=[],
                                    audio={"status": "unavailable", "code": "VIDEO_FRAME_DECODE_FAILED", "text": ""})
            size, digest = _digest(frame)
            frames.append({"path": str(frame.resolve()), "seconds": second, "bytes": size, "sha256": digest})
        if any(s.get("codec_type") == "audio" for s in streams):
            try:
                wav, audio_seconds = _audio_wav(source, out, deadline, video=True)
                audio = recognize(wav, culture, deadline)
                audio["seconds"] = audio_seconds
            except SafeInputError as exc:
                audio = _base_status("unavailable", exc.code, text="", culture=culture,
                                     engine="Windows-SAPI-offline")
        else:
            audio = _base_status("partial", "VIDEO_NO_AUDIO", text="", culture=culture,
                                 engine="Windows-SAPI-offline", seconds=0)
        status = "ready" if audio.get("status") == "ready" else "partial"
        return _base_status(status, None if status == "ready" else "VIDEO_AUDIO_PARTIAL",
                            duration=duration, frames=frames, audio=audio,
                            summary=f"最多4帧；音轨识别覆盖首{min(duration,60):g}秒")
    except SafeInputError as exc:
        return _base_status("unavailable", exc.code, frames=[],
                            audio={"status": "unavailable", "code": exc.code, "text": ""})


def _zip_preflight(path: Path) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ZIP_MEMBERS:
                raise SafeInputError("DOCUMENT_ARCHIVE_MEMBER_LIMIT")
            total = 0
            for info in infos:
                if info.file_size > MAX_ZIP_MEMBER_SIZE:
                    raise SafeInputError("DOCUMENT_ARCHIVE_MEMBER_SIZE")
                total += info.file_size
                if total > MAX_ZIP_TOTAL_SIZE:
                    raise SafeInputError("DOCUMENT_ARCHIVE_EXPANDED_LIMIT")
    except zipfile.BadZipFile:
        raise SafeInputError("DOCUMENT_ARCHIVE_INVALID") from None


def extract_text(source: Path) -> dict[str, Any]:
    ext = source.suffix.lower()
    try:
        if ext in {".txt", ".md", ".json", ".csv", ".tsv", ".py", ".js", ".ts", ".log", ".xml", ".yaml", ".yml"}:
            with source.open("r", encoding="utf-8-sig", errors="replace") as stream:
                text = stream.read(MAX_TEXT + 1)
        elif ext == ".pdf":
            try:
                from pypdf import PdfReader
            except ImportError:
                return _base_status("unavailable", "PDF_LIBRARY_MISSING", text="")
            reader = PdfReader(str(source), strict=False)
            if reader.is_encrypted:
                return _base_status("unavailable", "PDF_ENCRYPTED", text="")
            pieces = []
            for page in reader.pages[:20]:
                pieces.append(page.extract_text() or "")
                if sum(map(len, pieces)) > MAX_TEXT:
                    break
            text = "\n".join(pieces)[:MAX_TEXT + 1]
            if not text.strip():
                return _base_status("unavailable", "PDF_NO_TEXT_OR_SCANNED", text="")
        elif ext == ".docx":
            _zip_preflight(source)
            from docx import Document
            document = Document(str(source))
            text = "\n".join(p.text for p in document.paragraphs)
        elif ext == ".xlsx":
            _zip_preflight(source)
            from openpyxl import load_workbook
            workbook = load_workbook(str(source), read_only=True, data_only=True, keep_links=False)
            lines = []
            try:
                for sheet in workbook.worksheets[:8]:
                    for row in sheet.iter_rows(max_row=100, max_col=30, values_only=True):
                        lines.append("\t".join("" if value is None else str(value)[:300] for value in row))
                        if len(lines) >= 500 or sum(map(len, lines)) > MAX_TEXT:
                            break
                    if len(lines) >= 500 or sum(map(len, lines)) > MAX_TEXT:
                        break
            finally:
                workbook.close()
            text = "\n".join(lines)
        else:
            return _base_status("unavailable", "FILE_FORMAT_UNSUPPORTED", text="")
    except SafeInputError as exc:
        return _base_status("unavailable", exc.code, text="")
    except Exception as exc:
        # Keep only a stable class map; never expose local paths or library diagnostics.
        name = type(exc).__name__
        code = "DOCUMENT_READ_FAILED" if name not in {"BadZipFile", "InvalidFileException"} else "DOCUMENT_ARCHIVE_INVALID"
        return _base_status("unavailable", code, text="")
    truncated = len(text) > MAX_TEXT
    text = text[:MAX_TEXT]
    if not text.strip():
        return _base_status("unavailable", "DOCUMENT_NO_TEXT", text="")
    return _base_status("truncated" if truncated else "ready", "TEXT_TRUNCATED" if truncated else None,
                        text=text, summary=text[:500])


def handle(req: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    deadline = started + MAX_SECONDS
    op = req.get("op")
    if op not in {"image", "audio", "video", "text"}:
        return _base_status("unavailable", "OP_UNSUPPORTED")
    try:
        _root, _stage, source, out = _paths(req)
    except SafeInputError as exc:
        return _base_status("unavailable", exc.code)
    if op == "image":
        result = extract_image(source, out)
    elif op == "text":
        result = extract_text(source)
    else:
        culture = req.get("culture", "zh-CN")
        if not isinstance(culture, str):
            culture = ""
        if op == "audio":
            result = extract_audio(source, out, culture, deadline)
        else:
            result = extract_video(source, out, culture, deadline)
    if time.monotonic() > deadline:
        return _base_status("unavailable", "PROCESSING_TIMEOUT")
    return result


def main() -> int:
    try:
        request = json.load(sys.stdin)
        response = handle(request if isinstance(request, dict) else {})
    except Exception:
        response = _base_status("failed", "REQUEST_INVALID")
    sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
