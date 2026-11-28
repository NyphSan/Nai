"""Owner-private, revisioned interest state backed by validated exploration evidence.

This module only stores an explicitly selected exploration interest. It does not
infer mood, promote a durable preference, or access a provider.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Callable


SCHEMA = "nai-interest-state-v1"
VALID_STATUSES = {"active", "retired"}


class RevisionConflict(ValueError):
    """Raised when a write's expected revision does not match stored state."""


def _default_loader(root: Path, experience_id: str) -> dict[str, Any]:
    # Delayed import keeps this file easy to load in focused tooling/tests and
    # ensures the existing validator remains the authority for EXPERIENCE.
    import companion_exploration

    return companion_exploration._load_prior_record(root, experience_id, require_interest=True)


def state_file(profile_root: str | Path) -> Path:
    """Return the owner-private interest-state filename under a profile root."""
    return Path(profile_root) / "interest-state.json"


def _read_state_file(state_path: Path) -> dict[str, Any] | None:
    try:
        raw = state_path.read_bytes()
    except FileNotFoundError:
        return None
    if len(raw) > 16 * 1024:
        raise ValueError("interest_state_size_invalid")
    try:
        state = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("interest_state_invalid") from exc
    if not isinstance(state, dict):
        raise ValueError("interest_state_invalid")
    if (state.get("schema") != SCHEMA
            or state.get("subject") != "奈"
            or state.get("scope") != "owner_private"
            or state.get("status") not in VALID_STATUSES
            or not isinstance(state.get("revision"), int)
            or isinstance(state.get("revision"), bool)
            or state["revision"] < 1
            or not isinstance(state.get("interest"), str)
            or not state["interest"].strip()
            or len(state["interest"]) > 300
            or not isinstance(state.get("source"), dict)
            or not isinstance(state["source"].get("experience_id"), str)
            or not isinstance(state["source"].get("source_sha256"), str)
            or len(state["source"]["source_sha256"]) != 64):
        raise ValueError("interest_state_invalid")
    return state


def read_interest_state(state_path: str | Path) -> dict[str, Any] | None:
    """Return the current state, including its evidence source and revision."""
    return _read_state_file(Path(state_path))


@contextmanager
def _state_lock(lock_path: Path):
    """Serialize revision checks and replacement across local processes."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_file:
        if os.name == "nt":
            import msvcrt

            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp",
                                         delete=False) as handle:
            temp_name = handle.name
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        temp_name = None
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass


def revise_interest_state(
    state_path: str | Path,
    experiences_root: str | Path,
    experience_id: str,
    *,
    expected_revision: int,
    status: str = "active",
    revision_reason: str | None = None,
    decision_experience_id: str | None = None,
    loader: Callable[[Path, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Set the explicitly evidenced interest, or retire it, using revision CAS.

    Initial writes use ``expected_revision=0``. Repeating the same source and
    status at the current revision is idempotent and leaves the revision intact.
    """
    if status not in VALID_STATUSES:
        raise ValueError("interest_status_invalid")
    if revision_reason is not None and (not isinstance(revision_reason, str)
                                        or not revision_reason.strip() or len(revision_reason) > 300):
        raise ValueError("interest_revision_reason_invalid")
    if (not isinstance(expected_revision, int) or isinstance(expected_revision, bool)
            or expected_revision < 0):
        raise ValueError("expected_revision_invalid")

    state_path = Path(state_path)
    root = Path(experiences_root)
    validate = loader or _default_loader
    prior = validate(root, experience_id)
    if not isinstance(prior, dict) or prior.get("id") != experience_id:
        raise ValueError("experience_evidence_invalid")
    interest = prior.get("next_interest")
    occurred_at = prior.get("_occurred_at")
    if not isinstance(interest, str) or not interest.strip() or len(interest.strip()) > 300:
        raise ValueError("experience_interest_invalid")

    # The shared validator exposes this digest only after checking it against
    # the source excerpt; callers and tests cannot supply an unverified digest.
    source_hash = prior.get("source_sha256")
    if not isinstance(source_hash, str) or len(source_hash) != 64:
        raise ValueError("experience_evidence_invalid")
    source = {"experience_id": experience_id, "source_sha256": source_hash}
    if occurred_at is not None:
        source["occurred_at"] = occurred_at.isoformat()
    decision_source = None
    if decision_experience_id is not None:
        if status != "retired" or loader is not None:
            raise ValueError("interest_revision_evidence_invalid")
        from companion_exploration import _load_prior_record

        decision = _load_prior_record(root, decision_experience_id)
        retirement = decision.get("interest_retirement")
        if (not isinstance(retirement, dict) or retirement.get("prior_id") != experience_id
                or retirement.get("reason") != revision_reason):
            raise ValueError("interest_revision_evidence_invalid")
        decision_source = {"experience_id": decision_experience_id, "source_sha256": decision["source_sha256"]}

    with _state_lock(state_path.with_name(state_path.name + ".lock")):
        current = _read_state_file(state_path)
        current_revision = current["revision"] if current else 0
        if current_revision != expected_revision:
            raise RevisionConflict(f"expected_revision_mismatch:{current_revision}")
        if (current is not None and current["source"] == source
                and current["interest"] == interest.strip() and current["status"] == status
                and current.get("decision_source") == decision_source):
            return current
        state = {
            "schema": SCHEMA,
            "subject": "奈",
            "scope": "owner_private",
            "revision": current_revision + 1,
            "status": status,
            "interest": interest.strip(),
            "source": source,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "revision_reason": revision_reason or ("retired_explicitly" if status == "retired"
                                                   else "exploration_interest_recorded"),
        }
        if decision_source is not None:
            state["decision_source"] = decision_source
        encoded = (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _atomic_write(state_path, encoded)
        return state
