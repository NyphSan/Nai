"""Standalone, durable storage for the companion's selected appearance image.

This module deliberately has no event queue, UI, or vision-model dependency.
Callers provide the storage root. Image bytes are decoded before they are
persisted; filenames supplied by callers are never used as paths.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import uuid
from typing import Any, Iterator

from PIL import Image, UnidentifiedImageError


_MIME_BY_FORMAT = {
    "PNG": ("image/png", ".png"),
    "JPEG": ("image/jpeg", ".jpg"),
    "WEBP": ("image/webp", ".webp"),
}
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


class AppearanceError(ValueError):
    """A bounded and safe-to-return appearance storage error."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Serialize state transitions across threads and processes."""
    key = str(path.resolve())
    with _THREAD_LOCKS_GUARD:
        local_lock = _THREAD_LOCKS.setdefault(key, threading.RLock())
    with local_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b") as stream:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                if stream.read(1) == b"":
                    stream.seek(0)
                    stream.write(b"\0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class AppearanceStore:
    """Image asset store with monotonic selection versions and CAS receipts."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        max_bytes: int = 25 * 1024 * 1024,
        max_pixels: int = 16_000_000,
        max_width: int = 8192,
        max_height: int = 8192,
    ) -> None:
        raw_root = Path(root)
        if not raw_root.is_absolute():
            raise AppearanceError("ROOT_MUST_BE_ABSOLUTE")
        if min(max_bytes, max_pixels, max_width, max_height) <= 0:
            raise AppearanceError("LIMITS_MUST_BE_POSITIVE")
        self.root = raw_root.resolve()
        self.assets_dir = self.root / "assets"
        self.state_path = self.root / "state.json"
        self.lock_path = self.root / ".appearance.lock"
        self.max_bytes = max_bytes
        self.max_pixels = max_pixels
        self.max_width = max_width
        self.max_height = max_height
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        if self.assets_dir.is_symlink():
            raise AppearanceError("ASSET_ROOT_SYMLINK")
        with _file_lock(self.lock_path):
            if not self.state_path.exists():
                self._write_state(self._empty_state())
            else:
                self._read_state()

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "schema": "companion-appearance-v1",
            "version": 0,
            "current_asset_id": None,
            "recognized_description": None,
            "owner_description": None,
            "recognition": {"status": "not_requested", "task_id": None, "request_id": None, "updated_at": None},
        }

    def _read_state(self) -> dict[str, Any]:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise AppearanceError("STATE_UNREADABLE") from None
        if (not isinstance(state, dict) or state.get("schema") != "companion-appearance-v1"
                or not isinstance(state.get("version"), int) or state["version"] < 0):
            raise AppearanceError("STATE_INVALID")
        return state

    def _write_state(self, state: dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(state, stream, ensure_ascii=False, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, self.state_path)
        finally:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass

    def _asset_path(self, asset_id: str) -> Path:
        if not isinstance(asset_id, str) or not asset_id.startswith("ast_"):
            raise AppearanceError("ASSET_NOT_FOUND")
        # IDs are generated UUID hex strings; never use a caller's filename/path.
        token = asset_id[4:]
        if len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
            raise AppearanceError("ASSET_NOT_FOUND")
        return self.assets_dir / f"{asset_id}"

    def upload(self, data: bytes, *, filename: str | None = None) -> dict[str, Any]:
        """Decode and persist an image. ``filename`` is ignored by design."""
        del filename
        if not isinstance(data, bytes) or not data:
            raise AppearanceError("IMAGE_EMPTY")
        if len(data) > self.max_bytes:
            raise AppearanceError("IMAGE_TOO_LARGE")
        try:
            from io import BytesIO

            with Image.open(BytesIO(data)) as image:
                fmt = (image.format or "").upper()
                if fmt not in _MIME_BY_FORMAT:
                    raise AppearanceError("IMAGE_FORMAT_UNSUPPORTED")
                width, height = image.size
                if width <= 0 or height <= 0 or width > self.max_width or height > self.max_height or width * height > self.max_pixels:
                    raise AppearanceError("IMAGE_DIMENSIONS_EXCEEDED")
                image.verify()
            # verify() checks container structure; full decode catches truncation.
            with Image.open(BytesIO(data)) as image:
                image.load()
                if (image.format or "").upper() != fmt or image.size != (width, height):
                    raise AppearanceError("IMAGE_DECODE_FAILED")
        except AppearanceError:
            raise
        except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
            raise AppearanceError("IMAGE_DECODE_FAILED") from None
        mime, suffix = _MIME_BY_FORMAT[fmt]
        digest = hashlib.sha256(data).hexdigest()
        asset_id = "ast_" + uuid.uuid4().hex
        path = self._asset_path(asset_id).with_suffix(suffix)
        fd, temp_name = tempfile.mkstemp(prefix=".upload-", suffix=".tmp", dir=self.assets_dir)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            with _file_lock(self.lock_path):
                os.replace(temp_name, path)
        finally:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
        return {
            "asset_id": asset_id,
            "sha256": digest,
            "mime_type": mime,
            "bytes": len(data),
            "width": width,
            "height": height,
            "storage_key": path.name,
        }

    def select(self, asset_id: str) -> dict[str, Any]:
        with _file_lock(self.lock_path):
            path = self._find_asset_path(asset_id)
            if path is None or not path.is_file():
                raise AppearanceError("ASSET_NOT_FOUND")
            state = self._read_state()
            state["version"] += 1
            state["current_asset_id"] = asset_id
            state["recognized_description"] = None
            state["owner_description"] = None
            state["recognition"] = {
                "status": "pending", "task_id": None, "request_id": uuid.uuid4().hex, "updated_at": _now()
            }
            self._write_state(state)
            return self._public_state(state)

    def _find_asset_path(self, asset_id: str) -> Path | None:
        # Test only generated ID against fixed extensions; no user path joins.
        base = self._asset_path(asset_id)
        for suffix in (".png", ".jpg", ".webp"):
            candidate = base.with_suffix(suffix)
            if (not candidate.is_symlink() and candidate.is_file()
                    and candidate.parent.resolve() == self.assets_dir.resolve()):
                return candidate
        return None

    def list_assets(self) -> list[dict[str, Any]]:
        """Return stored image metadata for a caller-owned upload/selection UI."""
        with _file_lock(self.lock_path):
            result: list[dict[str, Any]] = []
            for path in sorted(self.assets_dir.iterdir()):
                if path.suffix.lower() not in {".png", ".jpg", ".webp"} or path.is_symlink():
                    continue
                asset_id = path.stem
                try:
                    self._asset_path(asset_id)
                    result.append(self._asset_metadata(path, asset_id))
                except (AppearanceError, OSError, KeyError):
                    # Ignore unrelated, incomplete, or unreadable files.
                    continue
            return result

    def read_asset(self, asset_id: str) -> tuple[str, bytes]:
        """Return original bytes for an authenticated preview by exact asset ID."""
        with _file_lock(self.lock_path):
            path = self._find_asset_path(asset_id)
            if path is None:
                raise AppearanceError("ASSET_NOT_FOUND")
            if path.stat().st_size > self.max_bytes:
                raise AppearanceError("IMAGE_TOO_LARGE")
            mime = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}[path.suffix]
            return mime, path.read_bytes()

    def apply_recognition(
        self,
        *,
        asset_id: str,
        version: int,
        request_id: str,
        status: str,
        description: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Commit a visual plugin receipt only if selection still matches (CAS).

        ``request_id`` is minted when selected or explicitly retried, and is
        rotated by owner correction. This also rejects same-version callbacks
        that arrive after the owner has corrected the description. This method
        stores a result; it does not call a vision model or assert that one ran.
        A failed receipt preserves a previously confirmed text.
        """
        if status not in {"recognized", "failed", "unrecognized"}:
            raise AppearanceError("RECOGNITION_STATUS_INVALID")
        if status == "recognized" and (not isinstance(description, str) or not description.strip()):
            raise AppearanceError("DESCRIPTION_REQUIRED")
        if description is not None and len(description) > 4000:
            raise AppearanceError("DESCRIPTION_TOO_LONG")
        with _file_lock(self.lock_path):
            state = self._read_state()
            if state.get("current_asset_id") != asset_id or state.get("version") != version:
                return {"accepted": False, "reason": "stale", "state": self._public_state(state)}
            recognition = state.get("recognition") or {}
            if recognition.get("status") != "pending" or recognition.get("request_id") != request_id:
                return {"accepted": False, "reason": "stale", "state": self._public_state(state)}
            asset_path = self._find_asset_path(asset_id)
            if asset_path is None:
                return {"accepted": False, "reason": "asset_missing", "state": self._public_state(state)}
            asset = self._asset_metadata(asset_path, asset_id)
            state["recognition"] = {
                "status": status, "task_id": task_id, "request_id": request_id, "updated_at": _now()
            }
            if status == "recognized":
                state["recognized_description"] = {
                    "text": description.strip(),
                    "source": "visual_plugin",
                    "asset_id": asset_id,
                    "sha256": asset["sha256"],
                    "version": version,
                    "task_id": task_id,
                    "updated_at": _now(),
                }
            self._write_state(state)
            return {"accepted": True, "reason": None, "state": self._public_state(state)}

    def begin_recognition(self, *, asset_id: str, version: int) -> dict[str, Any]:
        """Mint the CAS token for an actual caller-started visual request."""
        with _file_lock(self.lock_path):
            state = self._read_state()
            if state.get("current_asset_id") != asset_id or state.get("version") != version:
                return {"accepted": False, "reason": "stale", "state": self._public_state(state)}
            if self._find_asset_path(asset_id) is None:
                return {"accepted": False, "reason": "asset_missing", "state": self._public_state(state)}
            request_id = uuid.uuid4().hex
            state["recognition"] = {
                "status": "pending", "task_id": None, "request_id": request_id, "updated_at": _now()
            }
            self._write_state(state)
            return {"accepted": True, "reason": None, "request_id": request_id, "state": self._public_state(state)}

    def correct_description(self, text: str, *, asset_id: str, version: int) -> dict[str, Any]:
        if not isinstance(text, str) or not text.strip():
            raise AppearanceError("DESCRIPTION_REQUIRED")
        if len(text) > 4000:
            raise AppearanceError("DESCRIPTION_TOO_LONG")
        with _file_lock(self.lock_path):
            state = self._read_state()
            if state.get("current_asset_id") != asset_id or state.get("version") != version:
                return {"accepted": False, "reason": "stale", "state": self._public_state(state)}
            path = self._find_asset_path(asset_id)
            if path is None:
                return {"accepted": False, "reason": "asset_missing", "state": self._public_state(state)}
            asset = self._asset_metadata(path, asset_id)
            state["owner_description"] = {
                "text": text.strip(),
                "source": "owner_confirmed",
                "asset_id": asset_id,
                "sha256": asset["sha256"],
                "version": version,
                "task_id": None,
                "updated_at": _now(),
            }
            # Invalidate any in-flight model request without changing the
            # selected-image version or erasing the owner's confirmed text.
            state["recognition"] = {
                "status": "owner_corrected", "task_id": None,
                "request_id": uuid.uuid4().hex, "updated_at": _now(),
            }
            self._write_state(state)
            return {"accepted": True, "reason": None, "state": self._public_state(state)}

    def delete(self, asset_id: str) -> dict[str, Any]:
        with _file_lock(self.lock_path):
            path = self._find_asset_path(asset_id)
            if path is None:
                raise AppearanceError("ASSET_NOT_FOUND")
            state = self._read_state()
            is_current = state.get("current_asset_id") == asset_id
            if is_current:
                state["version"] += 1
                state["current_asset_id"] = None
                state["recognized_description"] = None
                state["owner_description"] = None
                state["recognition"] = {
                    "status": "not_requested", "task_id": None, "request_id": None, "updated_at": _now()
                }
            self._write_state(state)
            path.unlink(missing_ok=True)
            return self._public_state(state)

    def read_current(self, *, include_image_bytes: bool = False) -> dict[str, Any]:
        """Read compact status; raw bytes are opt-in for an actual visual call."""
        with _file_lock(self.lock_path):
            state = self._read_state()
            public = self._public_state(state)
            asset_id = state.get("current_asset_id")
            public["asset"] = None
            if asset_id:
                path = self._find_asset_path(asset_id)
                if path:
                    public["asset"] = self._asset_metadata(path, asset_id)
                    if include_image_bytes:
                        public["image_bytes"] = path.read_bytes()
                else:
                    public["asset"] = None
            return public

    def _asset_metadata(self, path: Path, asset_id: str) -> dict[str, Any]:
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
        with Image.open(path) as image:
            fmt = (image.format or "").upper()
            width, height = image.size
        mime, _ = _MIME_BY_FORMAT[fmt]
        return {
            "asset_id": asset_id,
            "sha256": digest.hexdigest(),
            "mime_type": mime,
            "bytes": size,
            "width": width,
            "height": height,
            "storage_key": path.name,
        }

    @staticmethod
    def _public_state(state: dict[str, Any]) -> dict[str, Any]:
        return {
            "version": state["version"],
            "current_asset_id": state.get("current_asset_id"),
            # Owner-confirmed text remains authoritative while model output is
            # retained separately for provenance and review.
            "description": state.get("owner_description") or state.get("recognized_description"),
            "recognized_description": state.get("recognized_description"),
            "recognition": state.get("recognition"),
        }

