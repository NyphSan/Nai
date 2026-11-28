"""Bounded, rebuildable retrieval-cue projection for settled experiences.

The projection is disposable derived data. Source candidates and events remain
authoritative; all reads reconcile the stored snapshot against them.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Iterable


INDEX_VERSION = "experience-cues-v1"
MAX_SCOPE_KEYS = 64
MAX_BACKFILL = 256
MAX_CUES = 6
MAX_CUE_CHARS = 48


def ensure_projection_schema(connection: sqlite3.Connection) -> None:
    """Create the isolated derived-data table; never alter source tables."""
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("connection must be sqlite3.Connection")
    connection.execute("""CREATE TABLE IF NOT EXISTS experience_retrieval_projection(
        scope_key TEXT NOT NULL,
        candidate_id TEXT NOT NULL,
        source_hash TEXT NOT NULL,
        candidate_revision INTEGER NOT NULL,
        index_version TEXT NOT NULL,
        retrieval_cues_json TEXT NOT NULL,
        cue_status TEXT NOT NULL CHECK(cue_status IN ('ready','missing')),
        PRIMARY KEY(scope_key,candidate_id)
    )""")


def _candidate_id(scope_key: str, event_id: str, source_hash: str) -> str:
    return hashlib.sha256(f"{scope_key}\0{event_id}\0{source_hash}".encode("utf-8")).hexdigest()[:32]


def _validated_cues(event_json: Any) -> tuple[list[str], str] | None:
    try:
        event = json.loads(event_json)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(event, dict):
        return None
    if "retrieval_cues" not in event:
        return [], "missing"
    cues = event["retrieval_cues"]
    if (not isinstance(cues, list) or len(cues) > MAX_CUES
            or any(not isinstance(cue, str) or not cue.strip() or len(cue) > MAX_CUE_CHARS for cue in cues)):
        return None
    normalized = [cue.strip() for cue in cues]
    return (normalized, "ready") if normalized else ([], "missing")


def _source_candidate(connection: sqlite3.Connection, scope_key: str, candidate_id: str) -> dict[str, Any] | None:
    row = connection.execute("""SELECT c.scope_key,c.candidate_id,c.event_id,c.source_hash,
                                      c.revision,c.state,e.state,e.candidate_id,e.source_hash,e.event_json
        FROM experience_candidates AS c
        JOIN experience_events AS e
          ON e.scope_key=c.scope_key AND e.event_id=c.event_id
        WHERE c.scope_key=? AND c.candidate_id=?""", (scope_key, candidate_id)).fetchone()
    if row is None:
        return None
    (row_scope, row_candidate, event_id, source_hash, revision, candidate_state,
     event_state, event_candidate, event_source_hash, event_json) = row
    if (row_scope != scope_key or row_candidate != candidate_id or candidate_state != "current"
            or event_state != "settled" or event_candidate != candidate_id
            or event_source_hash != source_hash or _candidate_id(scope_key, event_id, source_hash) != candidate_id
            or type(revision) is not int or revision < 1):
        return {"valid": False}
    try:
        event = json.loads(event_json)
    except (TypeError, json.JSONDecodeError):
        return {"valid": False}
    if (not isinstance(event, dict) or event.get("event_id") != event_id
            or event.get("source_hash") != source_hash):
        return {"valid": False}
    cue_data = _validated_cues(event_json)
    if cue_data is None:
        return {"valid": False}
    cues, cue_status = cue_data
    return {"valid": True, "scope_key": scope_key, "candidate_id": candidate_id,
            "event_id": event_id, "source_hash": source_hash, "candidate_revision": revision,
            "retrieval_cues": cues, "cue_status": cue_status}


def project_candidate(
    connection: sqlite3.Connection,
    scope_key: str,
    candidate_id: str,
    index_version: str = INDEX_VERSION,
) -> dict[str, Any]:
    """Idempotently project one currently settled candidate from source data."""
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("connection must be sqlite3.Connection")
    ensure_projection_schema(connection)
    if not isinstance(scope_key, str) or not scope_key or len(scope_key) > 200:
        raise ValueError("scope_key_invalid")
    if not isinstance(candidate_id, str) or not candidate_id or len(candidate_id) > 100:
        raise ValueError("candidate_id_invalid")
    if not isinstance(index_version, str) or not index_version or len(index_version) > 80:
        raise ValueError("index_version_invalid")
    source = _source_candidate(connection, scope_key, candidate_id)
    if source is None or not source.get("valid"):
        return {"status": "stale", "scope_key": scope_key, "candidate_id": candidate_id}
    cues = source["retrieval_cues"]
    connection.execute("""INSERT INTO experience_retrieval_projection
        (scope_key,candidate_id,source_hash,candidate_revision,index_version,retrieval_cues_json,cue_status)
        VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(scope_key,candidate_id) DO UPDATE SET
          source_hash=excluded.source_hash,
          candidate_revision=excluded.candidate_revision,
          index_version=excluded.index_version,
          retrieval_cues_json=excluded.retrieval_cues_json,
          cue_status=excluded.cue_status""",
        (scope_key, candidate_id, source["source_hash"], source["candidate_revision"], index_version,
         json.dumps(cues, ensure_ascii=False, separators=(",", ":")), source["cue_status"]))
    return {"status": "ready", "scope_key": scope_key, "candidate_id": candidate_id,
            "source_hash": source["source_hash"], "candidate_revision": source["candidate_revision"],
            "index_version": index_version, "cue_status": source["cue_status"],
            "retrieval_cues": cues}


def read_candidate_projection(
    connection: sqlite3.Connection,
    scope_key: str,
    candidate_id: str,
    index_version: str = INDEX_VERSION,
) -> dict[str, Any]:
    """Read a projection only when its complete source identity is still current."""
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("connection must be sqlite3.Connection")
    exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                ("experience_retrieval_projection",)).fetchone()
    if not exists:
        return {"status": "missing", "scope_key": scope_key, "candidate_id": candidate_id}
    row = connection.execute("""SELECT source_hash,candidate_revision,index_version,
                                      retrieval_cues_json,cue_status
        FROM experience_retrieval_projection WHERE scope_key=? AND candidate_id=?""",
        (scope_key, candidate_id)).fetchone()
    if row is None:
        # An old/non-current source candidate is stale even when it has not yet
        # been indexed; a genuinely unknown ID is simply missing.
        source_row = _source_candidate(connection,scope_key,candidate_id)
        return {"status": "stale" if source_row and not source_row.get("valid") else "missing", "scope_key": scope_key,
                "candidate_id": candidate_id}
    source = _source_candidate(connection, scope_key, candidate_id)
    if (source is None or not source.get("valid") or row[0] != source["source_hash"]
            or row[1] != source["candidate_revision"] or row[2] != index_version):
        return {"status": "stale", "scope_key": scope_key, "candidate_id": candidate_id}
    try:
        cues = json.loads(row[3])
    except (TypeError, json.JSONDecodeError):
        return {"status": "stale", "scope_key": scope_key, "candidate_id": candidate_id}
    if not isinstance(cues, list) or row[4] != source["cue_status"] or cues != source["retrieval_cues"]:
        return {"status": "stale", "scope_key": scope_key, "candidate_id": candidate_id}
    return {"status": "ready", "scope_key": scope_key, "candidate_id": candidate_id,
            "source_hash": source["source_hash"], "candidate_revision": source["candidate_revision"],
            "index_version": index_version, "cue_status": row[4], "retrieval_cues": cues}


def backfill_experience_projection(
    connection: sqlite3.Connection,
    scope_keys: Iterable[str],
    limit: int = MAX_BACKFILL,
    index_version: str = INDEX_VERSION,
) -> dict[str, Any]:
    """Project at most ``limit`` already-settled current candidates.

    This only reads source rows and writes the derived projection table. It does
    not enqueue, settle, rerun, or refill any experience event.
    """
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("connection must be sqlite3.Connection")
    keys = list(dict.fromkeys(scope_keys))
    if len(keys) > MAX_SCOPE_KEYS or any(not isinstance(key, str) or not key or len(key) > 200 for key in keys):
        raise ValueError("scope_keys_invalid")
    if type(limit) is not int or not 1 <= limit <= MAX_BACKFILL:
        raise ValueError(f"limit must be between 1 and {MAX_BACKFILL}")
    if not keys:
        return {"status": "ok", "processed": 0, "ready": 0, "missing_cues": 0, "stale": 0}
    ensure_projection_schema(connection)
    placeholders = ",".join("?" for _ in keys)
    rows = connection.execute(f"""SELECT c.scope_key,c.candidate_id
        FROM experience_candidates AS c
        JOIN experience_events AS e ON e.scope_key=c.scope_key AND e.event_id=c.event_id
        LEFT JOIN experience_retrieval_projection AS p ON p.scope_key=c.scope_key AND p.candidate_id=c.candidate_id
        WHERE c.scope_key IN ({placeholders}) AND c.state='current'
          AND e.state='settled' AND e.candidate_id=c.candidate_id
          AND (p.candidate_id IS NULL OR p.source_hash<>c.source_hash
               OR p.candidate_revision<>c.revision OR p.index_version<>?)
        ORDER BY c.created_at,c.event_id LIMIT ?""", (*keys,index_version,limit)).fetchall()
    ready = missing_cues = stale = 0
    for scope_key, candidate_id in rows:
        result = project_candidate(connection, scope_key, candidate_id, index_version)
        if result["status"] != "ready":
            stale += 1
        elif result["cue_status"] == "missing":
            missing_cues += 1
        else:
            ready += 1
    return {"status": "ok", "processed": len(rows), "ready": ready,
            "missing_cues": missing_cues, "stale": stale}
