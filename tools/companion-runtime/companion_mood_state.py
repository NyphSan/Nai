"""Owner-private transient mood state backed only by validated self-reports.

The exploration record remains the historical source of what Nai felt during
one experience. A separate ``mood_self_report`` may describe current mood;
the historical ``feeling`` field is never used here. Expiry masks the current
value but preserves its source-backed history. No feeling is inferred.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any, Callable

from companion_interest_state import _atomic_write, _state_lock


SCHEMA = "nai-companion-mood-state-v1"
DEFAULT_VALID_FOR_SECONDS = 60 * 60
MAX_STATE_BYTES = 256 * 1024


class RevisionConflict(ValueError):
    """Raised when a write's expected revision does not match stored state."""


def state_file(profile_root: str | Path) -> Path:
    """Return the owner-private mood-state filename under a profile root."""
    return Path(profile_root) / "mood-state.json"


def _parse_time(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError("mood_time_invalid")
    if result.tzinfo is None:
        raise ValueError("mood_time_invalid")
    return result.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _default_loader(experiences_root: Path, experience_id: str) -> dict[str, Any]:
    # The existing exploration validator checks the experience ID, source
    # excerpt/hash, observed quote, timestamp, and record schema.
    import companion_exploration

    return companion_exploration._load_prior_record(experiences_root, experience_id)


def _read_state_file(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    if len(raw) > MAX_STATE_BYTES:
        raise ValueError("mood_state_size_invalid")
    try:
        state = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("mood_state_invalid") from exc
    if (not isinstance(state, dict) or state.get("schema") != SCHEMA
            or state.get("subject") != "奈" or state.get("scope") != "owner_private"
            or type(state.get("revision")) is not int or state["revision"] < 1
            or not isinstance(state.get("history"), list) or not state["history"]):
        raise ValueError("mood_state_invalid")
    for report in state["history"]:
        _validate_report(report)
    return state


def _validate_report(report: Any) -> None:
    if not isinstance(report, dict):
        raise ValueError("mood_state_invalid")
    source = report.get("source")
    if (not isinstance(report.get("mood_self_report"), str)
            or not report["mood_self_report"].strip()
            or len(report["mood_self_report"]) > 300 or not isinstance(source, dict)
            or not isinstance(source.get("experience_id"), str)
            or not isinstance(source.get("source_sha256"), str)
            or len(source["source_sha256"]) != 64
            or not isinstance(source.get("occurred_at"), str)
            or type(report.get("valid_for_seconds")) is not int
            or report["valid_for_seconds"] <= 0):
        raise ValueError("mood_state_invalid")
    occurred_at = _parse_time(source["occurred_at"])
    expires_at = _parse_time(report.get("expires_at"))
    if expires_at != occurred_at + timedelta(seconds=report["valid_for_seconds"]):
        raise ValueError("mood_state_invalid")


def read_mood_state(
    state_path: str | Path,
    experiences_root: str | Path,
    *,
    scope: str = "owner_private",
    now: str | datetime | None = None,
    loader: Callable[[Path, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read current mood and history; an absent or expired report is unknown."""
    if scope != "owner_private":
        raise ValueError("mood_scope_invalid")
    current_time = _parse_time(now or datetime.now(timezone.utc))
    state = _read_state_file(Path(state_path))
    if state is None:
        return {"state": "unknown", "current": None, "history": [], "revision": 0,
                "scope": "owner_private"}
    report = state["history"][-1]
    validate = loader or _default_loader
    source = report["source"]
    try:
        evidence = validate(Path(experiences_root), source["experience_id"])
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("mood_source_invalid") from exc
    if (not isinstance(evidence, dict) or evidence.get("id") != source["experience_id"]
            or evidence.get("source_sha256") != source["source_sha256"]
            or evidence.get("_occurred_at") is None
            or _parse_time(evidence["_occurred_at"]) != _parse_time(source["occurred_at"])):
        raise ValueError("mood_source_mismatch")
    self_report = evidence.get("mood_self_report")
    if not isinstance(self_report, str) or not self_report.strip():
        return {"state": "unknown", "current": None,
                "history": [dict(item) for item in state["history"]],
                "revision": state["revision"], "scope": "owner_private"}
    if self_report.strip() != report["mood_self_report"]:
        raise ValueError("mood_source_mismatch")
    expires_at = _parse_time(report["expires_at"])
    if current_time >= expires_at:
        current = None
        result_state = "unknown"
    else:
        current = {"mood_self_report": report["mood_self_report"], "source": dict(source),
                   "valid_until": report["expires_at"]}
        result_state = "recorded"
    return {"state": result_state, "current": current,
            "history": [dict(item) for item in state["history"]],
            "revision": state["revision"], "scope": "owner_private"}


def record_mood_self_report(
    state_path: str | Path,
    experiences_root: str | Path,
    experience_id: str,
    *,
    expected_revision: int,
    valid_for_seconds: int = DEFAULT_VALID_FOR_SECONDS,
    scope: str = "owner_private",
    loader: Callable[[Path, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Persist one validated, explicit experience reflection with revision CAS."""
    if scope != "owner_private":
        raise ValueError("mood_scope_invalid")
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("expected_revision_invalid")
    if type(valid_for_seconds) is not int or valid_for_seconds <= 0:
        raise ValueError("mood_validity_invalid")
    validate = loader or _default_loader
    try:
        evidence = validate(Path(experiences_root), experience_id)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("mood_source_invalid") from exc
    if not isinstance(evidence, dict) or evidence.get("id") != experience_id:
        raise ValueError("mood_source_mismatch")
    self_report = evidence.get("mood_self_report")
    source_hash = evidence.get("source_sha256")
    occurred_at = evidence.get("_occurred_at")
    if (not isinstance(self_report, str) or not self_report.strip() or len(self_report.strip()) > 300
            or not isinstance(source_hash, str) or len(source_hash) != 64
            or occurred_at is None):
        raise ValueError("mood_self_report_missing")
    occurred_at = _parse_time(occurred_at)
    source = {"experience_id": experience_id, "source_sha256": source_hash,
              "occurred_at": _iso(occurred_at)}
    report = {"mood_self_report": self_report.strip(), "source": source,
              "valid_for_seconds": valid_for_seconds,
              "expires_at": _iso(occurred_at + timedelta(seconds=valid_for_seconds))}

    path = Path(state_path)
    with _state_lock(path.with_name(path.name + ".lock")):
        current = _read_state_file(path)
        revision = current["revision"] if current else 0
        if revision != expected_revision:
            raise RevisionConflict(f"expected_revision_mismatch:{revision}")
        if current and current["history"][-1] == report:
            return current
        history = list(current["history"]) if current else []
        history.append(report)
        state = {"schema": SCHEMA, "subject": "奈", "scope": "owner_private",
                 "revision": revision + 1, "history": history}
        encoded = (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(encoded) > MAX_STATE_BYTES:
            raise ValueError("mood_state_size_invalid")
        _atomic_write(path, encoded)
        return state
