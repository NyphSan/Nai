"""Bounded helpers for a source-scoped, fixed 24-hour native conversation page."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re

SESSION_SCOPE = "gptniang-visible-v1:session24h"
SESSION_TTL_SECONDS = 24 * 60 * 60
THREAD_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SOURCE_VALUES = {"qq_private", "qq_group"}


def _identity_ok(thread_id: str, source: str, route: str) -> bool:
    return (isinstance(thread_id, str) and THREAD_ID_RE.fullmatch(thread_id) is not None
            and source in SOURCE_VALUES and isinstance(route, str) and bool(route)
            and len(route) <= 120)


def _parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def session_window(db, thread_id: str, source: str, route: str) -> dict[str, str] | None:
    """Return a fixed page window from its earliest bound start, or no proof.

    Only the exact session24h scope, source, route and native thread participate.
    The first persisted native thread.started event is preferred. If no such event
    exists, the earliest bound run creation time is a conservative fallback: it
    can shorten a window but cannot extend it based on a later run.
    """
    if not _identity_ok(thread_id, source, route):
        return None
    try:
        rows = db.execute(
            "SELECT run_id,created_at FROM visible_agent_runs "
            "WHERE thread_id=? AND source=? AND route=? AND scope_version=? AND native_requested=1 "
            "ORDER BY created_at,run_id LIMIT 10001",
            (thread_id, source, route, SESSION_SCOPE),
        ).fetchall()
        if not rows or len(rows) > 10000:
            return None
        run_ids = [row["run_id"] if hasattr(row, "keys") else row[0] for row in rows]
        placeholders = ",".join("?" for _ in run_ids)
        events = db.execute(
            "SELECT e.run_id,e.at,e.metadata_json FROM visible_agent_events e "
            "JOIN visible_agent_runs r ON r.run_id=e.run_id "
            "WHERE e.event_type='thread.started' AND r.run_id IN (" + placeholders + ") "
            "AND r.thread_id=? AND r.source=? AND r.route=? AND r.scope_version=? AND r.native_requested=1 "
            "ORDER BY e.at,e.run_id,e.seq LIMIT 10001",
            (*run_ids, thread_id, source, route, SESSION_SCOPE),
        ).fetchall()
        if len(events) > 10000:
            return None
        starts: list[datetime] = []
        for event in events:
            at = event["at"] if hasattr(event, "keys") else event[1]
            raw_metadata = event["metadata_json"] if hasattr(event, "keys") else event[2]
            try:
                metadata = json.loads(raw_metadata)
            except (TypeError, ValueError):
                return None
            if not isinstance(metadata, dict) or metadata.get("thread_id") != thread_id:
                return None
            parsed = _parse_utc(at)
            if parsed is None:
                return None
            starts.append(parsed)
        if starts:
            opened = min(starts)
        else:
            created = [_parse_utc(row["created_at"] if hasattr(row, "keys") else row[1]) for row in rows]
            if not created or any(value is None for value in created):
                return None
            opened = min(created)
        return {"opened_at": _iso_utc(opened),
                "expires_at": _iso_utc(opened + timedelta(seconds=SESSION_TTL_SECONDS))}
    except Exception:
        return None


def session_is_sealed(db, thread_id: str, source: str, route: str) -> bool:
    """Fail closed when the exact session page carries a durable seal event."""
    if not _identity_ok(thread_id, source, route):
        return True
    try:
        rows = db.execute(
            "SELECT r.run_id,e.metadata_json FROM visible_agent_runs r "
            "JOIN visible_agent_events e ON e.run_id=r.run_id "
            "WHERE r.thread_id=? AND r.source=? AND r.route=? AND r.scope_version=? "
            "AND r.native_requested=1 AND e.event_type='session.sealed' LIMIT 10001",
            (thread_id, source, route, SESSION_SCOPE),
        ).fetchall()
        if len(rows) > 10000:
            return True
        for row in rows:
            raw = row["metadata_json"] if hasattr(row, "keys") else row[1]
            try:
                metadata = json.loads(raw)
            except (TypeError, ValueError):
                return True
            if (not isinstance(metadata, dict) or metadata.get("thread_id") != thread_id
                    or metadata.get("source") != source or metadata.get("route") != route):
                return True
        return bool(rows)
    except Exception:
        return True
