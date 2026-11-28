"""Owner-only appearance operations for the existing loopback persona panel."""
from pathlib import Path
import sys

IMAGE_LIMIT = 8 * 1024 * 1024


def _store_type(project: Path):
    sys.path.insert(0, str(project / "tools/companion-runtime"))
    from companion_appearance_assets import AppearanceError, AppearanceStore
    return AppearanceStore, AppearanceError


def _public_asset(asset):
    fields = ("asset_id", "sha256", "mime_type", "bytes", "width", "height")
    return {key: asset[key] for key in fields} if asset else None


def appearance(project: Path, profile: Path, operation="status", payload=None):
    store_type, error_type = _store_type(project)
    root = profile / "persona" / "appearance"
    if root.is_symlink() or root.resolve() != root.absolute():
        return 503, {"error": "appearance_root_unavailable"}
    if operation == "status" and not root.exists():
        return 200, {"current": {"version": 0, "asset": None}, "assets": [], "max_bytes": IMAGE_LIMIT}
    try:
        store = store_type(root, max_bytes=IMAGE_LIMIT)
        if operation == "image":
            return 200, store.read_asset(payload)
        if operation == "thumbnail":
            from io import BytesIO
            from PIL import Image
            _, original=store.read_asset(payload)
            with Image.open(BytesIO(original)) as image:
                image.thumbnail((120,120))
                output=BytesIO();image.save(output,"PNG")
            return 200, ("image/png",output.getvalue())
        if operation == "upload":
            if len(store.list_assets()) >= 30:
                return 409, {"error": "appearance_library_full"}
            return 201, {"asset": _public_asset(store.upload(payload))}
        if operation != "status":
            if not isinstance(payload, dict):
                return 400, {"error": "invalid_request"}
            action = payload.get("action")
            keys = {"select": {"action", "asset_id"}, "delete": {"action", "asset_id"},
                    "retry": {"action", "asset_id", "version"},
                    "correct": {"action", "asset_id", "version", "description"}}
            if action not in keys or set(payload) != keys[action]:
                return 400, {"error": "invalid_request"}
            asset_id = payload["asset_id"]
            if not isinstance(asset_id, str):
                return 400, {"error": "invalid_request"}
            if action == "select":
                store.select(asset_id)
            elif action == "delete":
                store.delete(asset_id)
            elif action == "retry":
                if type(payload["version"]) is not int:
                    return 400, {"error": "invalid_request"}
                result = store.begin_recognition(asset_id=asset_id, version=payload["version"])
                if result.get("accepted") is False:
                    return 409, {"error": "appearance_changed"}
            else:
                if type(payload["version"]) is not int:
                    return 400, {"error": "invalid_request"}
                result = store.correct_description(payload["description"], asset_id=asset_id, version=payload["version"])
                if not result["accepted"]:
                    return 409, {"error": "appearance_changed"}
        current = store.read_current()
        current["asset"] = _public_asset(current["asset"])
        if "recognition" in current:
            current["recognition"] = {k:v for k,v in current["recognition"].items() if k != "request_id"}
        return 200, {"current": current, "assets": [_public_asset(a) for a in store.list_assets()],
                     "max_bytes": IMAGE_LIMIT}
    except error_type as error:
        code = str(error)
        return (404 if code == "ASSET_NOT_FOUND" else 400), {"error": code}
