"""Persistent, scope-bound growth candidates layered onto the companion catalog.

This module stores references to existing experience events, not copies of their
contents. It intentionally does not perform retrieval: callers must provide a
query and current speaker/context when asking for applicable habits.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal


GROWTH_TABLES = frozenset({"growth_candidates", "growth_revisions", "growth_mentions", "growth_daily_projection",
                           "growth_curation_runs"})
TRIAL_DAYS = 7
TRIAL_USES = 5
MAX_ORDINARY_PER_CALL = 20
MAX_WEEKLY_CURATION = 20
DECAY_AFTER_DAYS = 15
DECAY_RECALL_THRESHOLD = 0.25
SHANGHAI_TIMEZONE = timezone(timedelta(hours=8))
MAX_SUMMARY = 800
MAX_KIND = 40
MAX_APPLICABILITY_JSON = 2000
MAX_ACQUIRED_SELF_JSON = 900
MAX_ACQUIRED_SELF_ITEMS = 3
MAX_ACQUIRED_SELF_STATEMENT = 400
MAX_ACQUIRED_SELF_EVIDENCE = 6
SELF_GROWTH_RELEASED = True
_SCOPE_FIELDS = ("personaId", "sessionId", "kind", "conversationId", "botId")
_LOW_IMPACT_KINDS = {"expression", "style", "format", "topic", "habit"}
_ACTIONS = {"retain", "reject", "modify", "withdraw", "trial", "delete"}


class GrowthStoreError(ValueError):
    """Raised when an input, source reference, or CAS operation is invalid."""


def _catalog_module():
    path = Path(__file__).with_name("companion_memory_catalog.py")
    spec = importlib.util.spec_from_file_location("_growth_memory_catalog", path)
    if spec is None or spec.loader is None:
        raise GrowthStoreError("catalog_unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def open_growth_store(project_root: str | Path) -> sqlite3.Connection:
    """Open the existing catalog for a verified route root; never create a DB."""
    root = Path(project_root).resolve(strict=True)
    catalog = _catalog_module()
    database = catalog._database_path(root, create=False)
    if database.is_symlink() or not database.is_file():
        raise GrowthStoreError("catalog_unavailable")
    connection = sqlite3.connect(database, timeout=10.0, isolation_level=None)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA busy_timeout=10000")
    return connection


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def normalize_scope(scope: dict[str, Any]) -> tuple[str, str]:
    """Match companion_learning's known five-field scope identity."""
    if not isinstance(scope, dict) or set(scope) != set(_SCOPE_FIELDS):
        raise GrowthStoreError("scope_invalid")
    normalized = {}
    for key in _SCOPE_FIELDS:
        value = scope[key]
        if not isinstance(value, str) or not value.strip() or len(value) > 200:
            raise GrowthStoreError("scope_invalid")
        normalized[key] = value.strip()
    if normalized["personaId"] != "wakaba_mutsumi" or normalized["kind"] not in {"private", "group", "desktop"}:
        raise GrowthStoreError("scope_invalid")
    encoded = _json(normalized)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest(), encoded


def _now(value: str | datetime | None = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise GrowthStoreError("timestamp_invalid") from exc
    else:
        raise GrowthStoreError("timestamp_invalid")
    if dt.tzinfo is None:
        raise GrowthStoreError("timestamp_invalid")
    return dt.astimezone(timezone.utc)


def _stamp(value: str | datetime | None = None) -> str:
    return _now(value).isoformat(timespec="seconds").replace("+00:00", "Z")


def _validate_source(connection: sqlite3.Connection, scope_key: str, event_id: str, source_hash: str) -> dict[str, Any]:
    if not isinstance(event_id, str) or not event_id or len(event_id) > 200:
        raise GrowthStoreError("source_event_invalid")
    if not isinstance(source_hash, str) or not source_hash or len(source_hash) > 256:
        raise GrowthStoreError("source_hash_invalid")
    present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "experience_events" not in present:
        raise GrowthStoreError("experience_source_unavailable")
    row = connection.execute("""SELECT source_hash,event_json,state FROM experience_events
        WHERE scope_key=? AND event_id=?""", (scope_key, event_id)).fetchone()
    # Automatic rules-review means no durable value was selected by that organizer;
    # it does not invalidate the original, scope-bound observation. Forgotten or
    # expired/redacted observations remain unavailable as evidence.
    if row is None or row[0] != source_hash or row[2] not in {"queued", "settled", "review"}:
        raise GrowthStoreError("experience_source_invalid")
    try:
        event = json.loads(row[1])
    except (TypeError, json.JSONDecodeError) as exc:
        raise GrowthStoreError("experience_source_invalid") from exc
    if not isinstance(event, dict) or event.get("event_id") != event_id or event.get("source_hash") != source_hash:
        raise GrowthStoreError("experience_source_invalid")
    return event


def _trial_allowed(kind: str, applicability: dict[str, Any], events: list[dict[str, Any]], commitment: bool) -> bool:
    speakers=applicability.get("speaker_ids")
    scenes=applicability.get("scenes")
    if (commitment or not isinstance(speakers,list) or len(speakers)!=1
            or not isinstance(speakers[0],str) or not speakers[0]
            or not isinstance(scenes,list) or len(scenes)!=1 or not isinstance(scenes[0],str) or not scenes[0]):
        return False
    if any(event.get("retention_kind") in {"explicit_agreement", "self_identity"} for event in events):
        return False
    if kind == "memory":
        return any(isinstance(event.get("correction"), dict) for event in events)
    if any(isinstance(event.get("correction"), dict) for event in events):
        return False
    if kind == "habit":
        terms=applicability.get("trigger_terms")
        return isinstance(terms,list) and any(isinstance(term,str) and term.strip() for term in terms)
    return kind in _LOW_IMPACT_KINDS


def _topic_trial_sources_allowed(events: list[dict[str, Any]], commitment: bool) -> bool:
    """Ordinary chat insights may trial as topics only from non-identity sources."""
    return (not commitment and bool(events) and not any(
        event.get("retention_kind") in {"explicit_agreement", "self_identity", "commitment"}
        or event.get("event_kind") in {"explicit_correction", "correction", "commitment"}
        or isinstance(event.get("correction"), dict)
        for event in events))


def _owner_corrected_topic_trial_allowed(applicability: dict[str, Any], events: list[dict[str, Any]],
                                         commitment: bool) -> bool:
    """Owner correction may retrial a scoped topic while identity/commitment stay excluded."""
    speakers=applicability.get("speaker_ids")
    scenes=applicability.get("scenes")
    if (commitment or not isinstance(speakers,list) or len(speakers)!=1
            or not isinstance(speakers[0],str) or not speakers[0]
            or not isinstance(scenes,list) or len(scenes)!=1 or not isinstance(scenes[0],str) or not scenes[0]):
        return False
    return bool(events) and not any(
        event.get("retention_kind") in {"explicit_agreement", "self_identity", "commitment"}
        or event.get("event_kind") == "commitment"
        for event in events)


def ensure_growth_schema(connection: sqlite3.Connection) -> None:
    """Add only the growth tables; existing catalog tables and rows are untouched."""
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("connection must be sqlite3.Connection")
    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute("""CREATE TABLE IF NOT EXISTS growth_candidates(
            scope_key TEXT NOT NULL, candidate_id TEXT NOT NULL, source_event_id TEXT NOT NULL,
            source_hash TEXT NOT NULL, revision INTEGER NOT NULL, summary TEXT NOT NULL,
            kind TEXT NOT NULL, applicability_json TEXT NOT NULL, metadata_json TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('candidate','trial','retained','rejected','withdrawn','expired')),
            protected INTEGER NOT NULL DEFAULT 0 CHECK(protected IN (0,1)),
            protection_reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            trial_started_at TEXT, trial_deadline TEXT, use_count INTEGER NOT NULL DEFAULT 0,
            mention_count INTEGER NOT NULL DEFAULT 0, last_mention_at TEXT,
            review_required INTEGER NOT NULL DEFAULT 0 CHECK(review_required IN (0,1)),
            dependency_ids_json TEXT NOT NULL DEFAULT '[]', decay_weight REAL NOT NULL DEFAULT 1.0,
            commitment INTEGER NOT NULL DEFAULT 0 CHECK(commitment IN (0,1)),
            PRIMARY KEY(scope_key,candidate_id))""")
        candidate_columns={row[1] for row in connection.execute("PRAGMA table_info(growth_candidates)")}
        if "commitment" not in candidate_columns:
            connection.execute("ALTER TABLE growth_candidates ADD COLUMN commitment INTEGER NOT NULL DEFAULT 0")
        connection.execute("""CREATE TABLE IF NOT EXISTS growth_revisions(
            scope_key TEXT NOT NULL, candidate_id TEXT NOT NULL, revision INTEGER NOT NULL,
            action TEXT NOT NULL, actor TEXT NOT NULL, snapshot_json TEXT NOT NULL, created_at TEXT NOT NULL,
            PRIMARY KEY(scope_key,candidate_id,revision))""")
        connection.execute("""CREATE TABLE IF NOT EXISTS growth_mentions(
            scope_key TEXT NOT NULL, candidate_id TEXT NOT NULL, source_event_id TEXT NOT NULL,
            source_hash TEXT NOT NULL, interaction_kind TEXT NOT NULL CHECK(interaction_kind IN ('mention','use')),
            outcome TEXT NOT NULL CHECK(outcome IN ('positive','negative','neutral')),
            result_summary TEXT NOT NULL DEFAULT '', occurred_at TEXT NOT NULL,
            PRIMARY KEY(scope_key,candidate_id,source_event_id,interaction_kind))""")
        connection.execute("""CREATE TABLE IF NOT EXISTS growth_daily_projection(
            scope_key TEXT NOT NULL, day TEXT NOT NULL, request_id TEXT NOT NULL,
            ordinary_count INTEGER NOT NULL, PRIMARY KEY(scope_key,day,request_id))""")
        connection.execute("""CREATE TABLE IF NOT EXISTS growth_curation_runs(
            scope_key TEXT NOT NULL, week_key TEXT NOT NULL, curated_at TEXT NOT NULL, result_json TEXT NOT NULL,
            PRIMARY KEY(scope_key,week_key))""")
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise


def _revision_snapshot(row: tuple[Any, ...]) -> dict[str, Any]:
    active=row[6] in {"trial","retained"} and not bool(row[14])
    return {"candidate_id": row[0], "revision": row[1], "summary": row[2], "kind": row[3],
            "applicability": json.loads(row[4]), "metadata": json.loads(row[5]), "state": row[6],
            "protected": bool(row[7]), "protection_reason": row[8], "trial_started_at": row[9],
            "trial_deadline": row[10], "use_count": row[11], "mention_count": row[12],
            "last_mention_at": row[13], "review_required": bool(row[14]),
            "dependency_ids": json.loads(row[15]), "decay_weight": row[16],
            "commitment": bool(row[17]), "recall_threshold": DECAY_RECALL_THRESHOLD,
            "created_at": row[18],
            "recallable": bool(active and (row[7] or row[17] or row[16] >= DECAY_RECALL_THRESHOLD))}


def _read_candidate(connection: sqlite3.Connection, scope_key: str, candidate_id: str):
    return connection.execute("""SELECT candidate_id,revision,summary,kind,applicability_json,metadata_json,
        state,protected,protection_reason,trial_started_at,trial_deadline,use_count,mention_count,
        last_mention_at,review_required,dependency_ids_json,decay_weight,commitment,created_at
        FROM growth_candidates WHERE scope_key=? AND candidate_id=?""", (scope_key, candidate_id)).fetchone()


def propose_candidate(
    connection: sqlite3.Connection, scope: dict[str, Any], *, source_event_id: str, source_hash: str,
    summary: str, kind: str, applicability: dict[str, Any], proposed_at: str | datetime | None = None,
    start_trial: bool = False, dependencies: list[str] | None = None, actor_id: str | None = None,
    source_plugin: str | None = None, commitment: bool = False,
    evidence_refs: list[dict[str, str]] | None = None, reflection_kind: str | None = None,
) -> dict[str, Any]:
    """Persist a candidate against an existing queued/settled experience row."""
    ensure_growth_schema(connection)
    scope_key, _ = normalize_scope(scope)
    if not isinstance(summary, str) or not summary.strip() or len(summary) > MAX_SUMMARY:
        raise GrowthStoreError("summary_invalid")
    if not isinstance(kind, str) or not kind.strip() or len(kind) > MAX_KIND:
        raise GrowthStoreError("kind_invalid")
    if reflection_kind is not None and (not isinstance(reflection_kind,str)
            or reflection_kind not in {"memory","habit","feeling"}):
        raise GrowthStoreError("reflection_kind_invalid")
    if not isinstance(applicability, dict) or len(_json(applicability)) > MAX_APPLICABILITY_JSON:
        raise GrowthStoreError("applicability_invalid")
    if type(commitment) is not bool:
        raise GrowthStoreError("commitment_invalid")
    evidence_refs=evidence_refs or []
    if (not isinstance(evidence_refs,list) or len(evidence_refs)>6
            or any(not isinstance(ref,dict) or set(ref)!={"event_id","source_hash"} for ref in evidence_refs)):
        raise GrowthStoreError("evidence_refs_invalid")
    dependencies = dependencies or []
    if not isinstance(dependencies, list) or len(dependencies) > 30 or any(not isinstance(x, str) or not x for x in dependencies):
        raise GrowthStoreError("dependencies_invalid")
    event = _validate_source(connection, scope_key, source_event_id, source_hash)
    normalized_refs=[]
    source_events=[event]
    seen_refs={(source_event_id,source_hash)}
    for ref in evidence_refs:
        event_id,ref_hash=ref["event_id"],ref["source_hash"]
        if (event_id,ref_hash) in seen_refs:
            raise GrowthStoreError("evidence_refs_invalid")
        source_events.append(_validate_source(connection,scope_key,event_id,ref_hash))
        seen_refs.add((event_id,ref_hash))
        normalized_refs.append({"event_id":event_id,"source_hash":ref_hash})
    # Preserve source/proposal subsecond precision for both comparison and storage.
    stamp = _now(proposed_at).isoformat().replace("+00:00", "Z")
    if event.get("occurred_at") and _now(stamp)<_now(event["occurred_at"]):
        raise GrowthStoreError("proposal_before_source")
    proposal_identity = _json({"kind":kind.strip(),"summary":summary.strip(),"applicability":applicability,
                               "dependencies":dependencies,"commitment":commitment,"evidence_refs":normalized_refs})
    candidate_id = hashlib.sha256(f"growth\0{scope_key}\0{source_event_id}\0{source_hash}\0{proposal_identity}".encode("utf-8")).hexdigest()[:32]
    metadata = {"actor_id": actor_id if actor_id is not None else event.get("actor_id"),
                "source_plugin": source_plugin, "source_event_kind": event.get("event_kind"),
                "source_event_id": source_event_id, "source_hash": source_hash,"evidence_refs":normalized_refs,
                "semantic_kind":kind.strip(),"reflection_kind":reflection_kind or kind.strip()}
    state = "trial" if start_trial and _trial_allowed(kind,applicability,source_events,commitment) else "candidate"
    started = stamp if state == "trial" else None
    deadline = _stamp(_now(stamp) + timedelta(days=TRIAL_DAYS)) if started else None
    connection.execute("BEGIN IMMEDIATE")
    try:
        exists = _read_candidate(connection, scope_key, candidate_id)
        if exists:
            connection.execute("COMMIT")
            return {"status": "exists", "candidate_id": candidate_id, "revision": exists[1], "state": exists[6]}
        connection.execute("""INSERT INTO growth_candidates(scope_key,candidate_id,source_event_id,source_hash,
            revision,summary,kind,applicability_json,metadata_json,state,created_at,updated_at,trial_started_at,
            trial_deadline,dependency_ids_json,commitment) VALUES(?,?,?,?,1,?,?,?,?,?,?,?,?,?,?,?)""",
            (scope_key,candidate_id,source_event_id,source_hash,summary.strip(),kind.strip(),_json(applicability),
             _json(metadata),state,stamp,stamp,started,deadline,_json(dependencies),int(commitment)))
        row = _read_candidate(connection, scope_key, candidate_id)
        connection.execute("INSERT INTO growth_revisions VALUES(?,?,?,?,?,?,?)",
            (scope_key,candidate_id,1,"propose", "llm", _json(_revision_snapshot(row)),stamp))
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise
    return {"status": "created", "candidate_id": candidate_id, "revision": 1, "state": state,
            "trial_deadline": deadline}


def _record_interaction(connection: sqlite3.Connection, scope: dict[str, Any], candidate_id: str,
                        *, source_event_id: str, source_hash: str, occurred_at: str | datetime | None,
                        kind: Literal["mention", "use"], outcome: Literal["positive", "negative", "neutral"],
                        result_summary: str = "") -> dict[str, Any]:
    ensure_growth_schema(connection)
    scope_key, _ = normalize_scope(scope)
    event = _validate_source(connection, scope_key, source_event_id, source_hash)
    if not isinstance(candidate_id, str) or not candidate_id or len(candidate_id) > 100:
        raise GrowthStoreError("candidate_id_invalid")
    if outcome not in {"positive", "negative", "neutral"}:
        raise GrowthStoreError("outcome_invalid")
    if not isinstance(result_summary, str) or len(result_summary) > 500:
        raise GrowthStoreError("result_summary_invalid")
    source_occurred=event.get("occurred_at")
    if not source_occurred:
        raise GrowthStoreError("independent_source_required")
    source_time=_now(source_occurred)
    # Compare the original instants before serialization; QQ uses millisecond
    # timestamps, whereas the display/storage stamp intentionally uses seconds.
    if occurred_at is not None and _now(occurred_at)!=source_time:
        raise GrowthStoreError("independent_source_required")
    stamp=_stamp(source_time)
    connection.execute("BEGIN IMMEDIATE")
    try:
        row = _read_candidate(connection, scope_key, candidate_id)
        if row is None:
            raise GrowthStoreError("candidate_missing")
        candidate_source=connection.execute("SELECT source_event_id,source_hash FROM growth_candidates WHERE scope_key=? AND candidate_id=?",
                                           (scope_key,candidate_id)).fetchone()
        if candidate_source is None or source_event_id == candidate_source[0] or source_hash == candidate_source[1]:
            raise GrowthStoreError("independent_source_required")
        base_row=connection.execute("SELECT event_json FROM experience_events WHERE scope_key=? AND event_id=?",
                                    (scope_key,candidate_source[0])).fetchone()
        created_row=connection.execute("SELECT created_at FROM growth_candidates WHERE scope_key=? AND candidate_id=?",
                                       (scope_key,candidate_id)).fetchone()
        try:
            base_event=json.loads(base_row[0]) if base_row else {}
            base_time=_now(base_event.get("occurred_at"))
        except (TypeError, GrowthStoreError) as exc:
            raise GrowthStoreError("independent_source_required") from exc
        if source_time <= max(base_time,_now(created_row[0])):
            raise GrowthStoreError("independent_source_required")
        existing = connection.execute("""SELECT 1 FROM growth_mentions WHERE scope_key=? AND candidate_id=?
            AND source_event_id=? AND interaction_kind=?""", (scope_key,candidate_id,source_event_id,kind)).fetchone()
        if existing:
            connection.execute("COMMIT")
            return {"status": "duplicate", "candidate_id": candidate_id, "kind": kind}
        connection.execute("INSERT INTO growth_mentions VALUES(?,?,?,?,?,?,?,?)",
            (scope_key,candidate_id,source_event_id,source_hash,kind,outcome,result_summary.strip(),stamp))
        column = "mention_count" if kind == "mention" else "use_count"
        if kind == "mention":
            reset = 1.0 if outcome != "negative" else None
            if reset is not None:
                connection.execute(f"UPDATE growth_candidates SET {column}={column}+1,last_mention_at=?,decay_weight=1.0,updated_at=? WHERE scope_key=? AND candidate_id=?",
                                   (stamp,stamp,scope_key,candidate_id))
            else:
                connection.execute(f"UPDATE growth_candidates SET {column}={column}+1,last_mention_at=?,updated_at=? WHERE scope_key=? AND candidate_id=?",
                                   (stamp,stamp,scope_key,candidate_id))
        else:
            connection.execute(f"UPDATE growth_candidates SET {column}={column}+1,updated_at=? WHERE scope_key=? AND candidate_id=?",
                               (stamp,scope_key,candidate_id))
            if outcome == "negative":
                connection.execute("UPDATE growth_candidates SET review_required=1 WHERE scope_key=? AND candidate_id=?",
                                   (scope_key,candidate_id))
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    return {"status": "recorded", "candidate_id": candidate_id, "kind": kind,
            "source_event_id": source_event_id, "actor_id": event.get("actor_id")}


def record_independent_mention(connection: sqlite3.Connection, scope: dict[str, Any], candidate_id: str,
                               *, source_event_id: str, source_hash: str, occurred_at: str | datetime | None = None,
                               outcome: Literal["positive", "negative", "neutral"] = "neutral",
                               result_summary: str = "") -> dict[str, Any]:
    """Count one explicit independent event; retrieval/self-review must not call this."""
    return _record_interaction(connection, scope,candidate_id,source_event_id=source_event_id,
        source_hash=source_hash,occurred_at=occurred_at,kind="mention",outcome=outcome,result_summary=result_summary)


def record_adoption_result(connection: sqlite3.Connection, scope: dict[str, Any], candidate_id: str,
                           *, source_event_id: str, source_hash: str, occurred_at: str | datetime | None = None,
                           outcome: Literal["positive", "negative", "neutral"], result_summary: str = "") -> dict[str, Any]:
    """Record actual behavior use and an independently observed outcome."""
    return _record_interaction(connection, scope,candidate_id,source_event_id=source_event_id,
        source_hash=source_hash,occurred_at=occurred_at,kind="use",outcome=outcome,result_summary=result_summary)


def _cas_action(connection: sqlite3.Connection, scope: dict[str, Any], candidate_id: str, *,
                expected_revision: int, action: Literal["retain", "reject", "modify", "withdraw", "trial", "delete"],
                actor: str, replacement: dict[str, Any] | None = None, now: str | datetime | None = None) -> dict[str, Any]:
    ensure_growth_schema(connection)
    scope_key, _ = normalize_scope(scope)
    if actor != "master":
        raise GrowthStoreError("owner_authorization_required")
    if action not in _ACTIONS or type(expected_revision) is not int or expected_revision < 1:
        raise GrowthStoreError("invalid_action")
    stamp = _stamp(now)
    connection.execute("BEGIN IMMEDIATE")
    try:
        row = _read_candidate(connection, scope_key, candidate_id)
        if row is None:
            raise GrowthStoreError("candidate_missing")
        if row[1] != expected_revision:
            raise GrowthStoreError("revision_conflict")
        current = _revision_snapshot(row)
        if current["protected"] and actor != "master":
            raise GrowthStoreError("owner_authorization_required")
        if action == "delete":
            connection.execute("UPDATE growth_candidates SET review_required=1 WHERE scope_key=? AND dependency_ids_json LIKE ?",
                               (scope_key,f'%"{candidate_id}"%'))
            connection.execute("DELETE FROM growth_mentions WHERE scope_key=? AND candidate_id=?",(scope_key,candidate_id))
            connection.execute("DELETE FROM growth_revisions WHERE scope_key=? AND candidate_id=?",(scope_key,candidate_id))
            connection.execute("DELETE FROM growth_candidates WHERE scope_key=? AND candidate_id=?",(scope_key,candidate_id))
            connection.execute("COMMIT")
            return {"status":"deleted","candidate_id":candidate_id,"source_event_preserved":True}
        new_state = {"retain":"retained", "reject":"rejected", "modify":row[6], "withdraw":"withdrawn", "trial":"trial"}[action]
        summary, kind, applicability = row[2], row[3], json.loads(row[4])
        metadata=json.loads(row[5])
        trial_started=row[9]; trial_deadline=row[10]; use_count=row[11]
        if action == "modify":
            if not isinstance(replacement, dict):
                raise GrowthStoreError("replacement_required")
            summary = replacement.get("summary", summary)
            kind = replacement.get("kind", kind)
            applicability = replacement.get("applicability", applicability)
            if not isinstance(summary, str) or not summary.strip() or len(summary) > MAX_SUMMARY:
                raise GrowthStoreError("summary_invalid")
            if not isinstance(kind, str) or not kind.strip() or len(kind) > MAX_KIND:
                raise GrowthStoreError("kind_invalid")
            if not isinstance(applicability, dict) or len(_json(applicability)) > MAX_APPLICABILITY_JSON:
                raise GrowthStoreError("applicability_invalid")
            if row[3] == "acquired_self":
                if kind != "acquired_self" or applicability != json.loads(row[4]):
                    raise GrowthStoreError("acquired_self_correction_shape_invalid")
                prior_self = metadata.get("self_state")
                if not isinstance(prior_self, dict):
                    raise GrowthStoreError("acquired_self_state_invalid")
                corrected_self = {key: prior_self.get(key) for key in
                    ("dimension", "statement", "previous_understanding", "applicability",
                     "counterevidence", "visibility", "stability")}
                corrected_self.update(statement=summary.strip(), previous_understanding=row[2])
                metadata["self_state"] = {**prior_self, **_validate_acquired_self_proposal(corrected_self)}
                metadata["owner_corrected"] = True
                # A new revision does not inherit evidence of using the old wording.
                use_count = 0
            if row[3] == "memory" and row[6] in {"candidate", "trial"}:
                # A direct owner correction gives a safe candidate one bounded
                # retrial; it does not promote it to permanent retention.
                kind = "topic"
                metadata["reflection_kind"] = metadata.get("reflection_kind", "memory")
                metadata["owner_corrected"] = True
                source_events=[]
                try:
                    source_events.append(_validate_source(connection,scope_key,
                        metadata["source_event_id"],metadata["source_hash"]))
                    for ref in metadata.get("evidence_refs",[]):
                        source_events.append(_validate_source(connection,scope_key,ref["event_id"],ref["source_hash"]))
                except (KeyError,TypeError,GrowthStoreError):
                    source_events=[]
                eligible=_owner_corrected_topic_trial_allowed(applicability,source_events,current["commitment"])
                if eligible:
                    new_state="trial"
                    trial_started=stamp
                    trial_deadline=_stamp(_now(stamp)+timedelta(days=TRIAL_DAYS))
                    use_count=0
                else:
                    # An unsafe/unsupported memory remains reviewable but is no
                    # longer recallable as a trial topic.
                    new_state="candidate"
                    trial_started=None
                    trial_deadline=None
                    use_count=0
        if action == "trial":
            source_events=[_validate_source(connection,scope_key,metadata["source_event_id"],metadata["source_hash"])]
            for ref in metadata.get("evidence_refs",[]):
                source_events.append(_validate_source(connection,scope_key,ref["event_id"],ref["source_hash"]))
            if not _trial_allowed(kind,applicability,source_events,current["commitment"]):
                raise GrowthStoreError("trial_not_eligible")
            trial_started=stamp
            trial_deadline=_stamp(_now(stamp)+timedelta(days=TRIAL_DAYS))
            use_count=0
        if kind == "acquired_self":
            trial_deadline = None
        if action == "modify":
            metadata["semantic_kind"]=kind.strip()
        revision = expected_revision + 1
        connection.execute("""UPDATE growth_candidates SET revision=?,summary=?,kind=?,applicability_json=?,metadata_json=?,
            state=?,updated_at=?,review_required=0,trial_started_at=?,trial_deadline=?,use_count=?
            WHERE scope_key=? AND candidate_id=?""",
            (revision,summary.strip(),kind.strip(),_json(applicability),_json(metadata),new_state,stamp,
             trial_started,trial_deadline,use_count,scope_key,candidate_id))
        if action == "withdraw":
            connection.execute("""UPDATE growth_candidates SET review_required=1
                WHERE scope_key=? AND candidate_id<>? AND dependency_ids_json LIKE ?""",
                (scope_key,candidate_id,f'%"{candidate_id}"%'))
        updated = _read_candidate(connection,scope_key,candidate_id)
        connection.execute("INSERT INTO growth_revisions VALUES(?,?,?,?,?,?,?)",
            (scope_key,candidate_id,revision,action,actor,_json(_revision_snapshot(updated)),stamp))
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    return {"status": "updated", "candidate_id": candidate_id, "revision": revision, "state": new_state}


def review_candidate(connection: sqlite3.Connection, scope: dict[str, Any], candidate_id: str, *,
                     expected_revision: int, action: Literal["retain", "reject", "modify", "withdraw", "trial", "delete"],
                     actor: str = "master", replacement: dict[str, Any] | None = None,
                     now: str | datetime | None = None) -> dict[str, Any]:
    return _cas_action(connection,scope,candidate_id,expected_revision=expected_revision,
                       action=action,actor=actor,replacement=replacement,now=now)


def authorize_protection(connection: sqlite3.Connection, scope: dict[str, Any], candidate_id: str, *,
                         expected_revision: int, actor: str, authorized: bool, reason: str = "",
                         now: str | datetime | None = None) -> dict[str, Any]:
    ensure_growth_schema(connection)
    scope_key, _ = normalize_scope(scope)
    if actor != "master":
        raise GrowthStoreError("owner_authorization_required")
    if type(expected_revision) is not int or type(authorized) is not bool or len(reason) > 300:
        raise GrowthStoreError("invalid_input")
    stamp = _stamp(now)
    connection.execute("BEGIN IMMEDIATE")
    try:
        row = _read_candidate(connection,scope_key,candidate_id)
        if row is None:
            raise GrowthStoreError("candidate_missing")
        if row[1] != expected_revision:
            raise GrowthStoreError("revision_conflict")
        revision = expected_revision + 1
        connection.execute("UPDATE growth_candidates SET protected=?,protection_reason=?,revision=?,updated_at=? WHERE scope_key=? AND candidate_id=?",
            (int(authorized),reason.strip() if authorized else "",revision,stamp,scope_key,candidate_id))
        updated = _read_candidate(connection,scope_key,candidate_id)
        connection.execute("INSERT INTO growth_revisions VALUES(?,?,?,?,?,?,?)",
            (scope_key,candidate_id,revision,"protect" if authorized else "unprotect",actor,_json(_revision_snapshot(updated)),stamp))
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    return {"status":"updated","candidate_id":candidate_id,"revision":revision,"protected":authorized}


def get_candidate(connection: sqlite3.Connection, scope: dict[str, Any], candidate_id: str, *,
                  now: str | datetime | None = None, read_only: bool = False) -> dict[str, Any] | None:
    if not read_only:
        ensure_growth_schema(connection)
    elif not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='growth_candidates'").fetchone():
        return None
    scope_key, _ = normalize_scope(scope)
    row = _read_candidate(connection,scope_key,candidate_id)
    if not row:
        return None
    item=_revision_snapshot(row)
    item["decay_weight"]=_effective_decay_weight(item["last_mention_at"] or item["created_at"],_now(now))
    item["recall_threshold"]=DECAY_RECALL_THRESHOLD
    item["recallable"]=bool(item["state"] in {"trial","retained"} and not item["review_required"]
                            and (item["protected"] or item["commitment"] or item["decay_weight"]>=DECAY_RECALL_THRESHOLD))
    return item


def list_candidates(connection: sqlite3.Connection, scope: dict[str, Any], *, state: str | None = None,
                    limit: int = 50, read_only: bool = False) -> list[dict[str, Any]]:
    if not read_only:
        ensure_growth_schema(connection)
    elif not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='growth_candidates'").fetchone():
        return []
    scope_key, _ = normalize_scope(scope)
    if type(limit) is not int or not 1 <= limit <= 200:
        raise GrowthStoreError("limit_invalid")
    if state is not None and state not in {"candidate","trial","retained","rejected","withdrawn","expired"}:
        raise GrowthStoreError("state_invalid")
    where = "scope_key=?" + (" AND state=?" if state else "")
    params = (scope_key,state,limit) if state else (scope_key,limit)
    rows = connection.execute(f"""SELECT candidate_id FROM growth_candidates WHERE {where}
        ORDER BY protected DESC, last_mention_at DESC, created_at DESC LIMIT ?""",params).fetchall()
    return [get_candidate(connection,scope,row[0],read_only=read_only) for row in rows]


def _curation_week_key(now: str | datetime | None, week_key: str | None) -> str:
    if week_key is None:
        date=_now(now).astimezone(SHANGHAI_TIMEZONE).date()
        return (date-timedelta(days=date.weekday())).isoformat()
    if not isinstance(week_key,str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}",week_key):
        raise GrowthStoreError("week_key_invalid")
    try:
        date=datetime.strptime(week_key,"%Y-%m-%d").date()
    except (TypeError,ValueError) as exc:
        raise GrowthStoreError("week_key_invalid") from exc
    if date.weekday()!=0:
        raise GrowthStoreError("week_key_invalid")
    return date.isoformat()


def weekly_curate(connection: sqlite3.Connection, scope: dict[str, Any], *, now: str | datetime | None = None,
                  limit: int = MAX_WEEKLY_CURATION, week_key: str | None = None) -> dict[str, Any]:
    """Promote the evidence-ranked top ordinary candidates, at most 20 per call."""
    ensure_growth_schema(connection)
    scope_key, _ = normalize_scope(scope)
    if type(limit) is not int or not 1 <= limit <= MAX_WEEKLY_CURATION:
        raise GrowthStoreError("limit_invalid")
    stamp = _stamp(now)
    week_key=_curation_week_key(now,week_key)
    connection.execute("BEGIN IMMEDIATE")
    try:
        prior=connection.execute("SELECT result_json FROM growth_curation_runs WHERE scope_key=? AND week_key=?",
                                 (scope_key,week_key)).fetchone()
        if prior:
            connection.execute("COMMIT")
            return {"status":"already_curated","week_key":week_key,"result":json.loads(prior[0])}
        # Trials stop collecting evidence at five actual uses or seven days and
        # require owner review; they are never silently promoted by a scheduler.
        trial_rows = connection.execute("""SELECT candidate_id,revision,use_count,trial_started_at
            FROM growth_candidates WHERE scope_key=? AND state='trial' AND review_required=0
              AND kind<>'acquired_self'""",(scope_key,)).fetchall()
        for candidate_id,revision,use_count,started in trial_rows:
            if use_count >= TRIAL_USES or (started and _now(stamp) >= _now(started)+timedelta(days=TRIAL_DAYS)):
                new_revision=revision+1
                connection.execute("UPDATE growth_candidates SET state='candidate',review_required=1,revision=?,updated_at=? WHERE scope_key=? AND candidate_id=?",
                                   (new_revision,stamp,scope_key,candidate_id))
                updated=_read_candidate(connection,scope_key,candidate_id)
                connection.execute("INSERT INTO growth_revisions VALUES(?,?,?,?,?,?,?)",
                    (scope_key,candidate_id,new_revision,"trial_complete_review","system",_json(_revision_snapshot(updated)),stamp))
        rows = connection.execute("""SELECT candidate_id,revision,mention_count,last_mention_at,created_at
            FROM growth_candidates WHERE scope_key=? AND protected=0 AND commitment=0 AND state IN ('candidate','trial')
              AND kind<>'acquired_self' AND review_required=0 AND (mention_count>0 OR use_count>0) ORDER BY mention_count DESC,
              CASE WHEN state='trial' THEN 0 ELSE 1 END,
              COALESCE(last_mention_at,created_at) DESC,candidate_id LIMIT ?""",(scope_key,limit)).fetchall()
        promoted=[]
        for candidate_id,revision,mentions,last_mention,created in rows:
            # Trial eligibility is resolved above; ordinary candidates use explicit event evidence only.
            if connection.execute("SELECT state FROM growth_candidates WHERE scope_key=? AND candidate_id=?",
                                  (scope_key,candidate_id)).fetchone()[0] == "trial":
                continue
            new_revision=revision+1
            connection.execute("UPDATE growth_candidates SET state='retained',revision=?,updated_at=? WHERE scope_key=? AND candidate_id=?",
                               (new_revision,stamp,scope_key,candidate_id))
            updated=_read_candidate(connection,scope_key,candidate_id)
            connection.execute("INSERT INTO growth_revisions VALUES(?,?,?,?,?,?,?)",
                (scope_key,candidate_id,new_revision,"weekly_retain","system",_json(_revision_snapshot(updated)),stamp))
            promoted.append(candidate_id)
        result={"status":"curated","week_key":week_key,"promoted":promoted,"count":len(promoted),"limit":limit}
        connection.execute("INSERT INTO growth_curation_runs VALUES(?,?,?,?)",(scope_key,week_key,stamp,_json(result)))
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    return result


def decay_candidates(connection: sqlite3.Connection, scope: dict[str, Any], *, now: str | datetime | None = None) -> dict[str, Any]:
    """Apply visible age decay after 15 days, retaining dormant rows for evidence-led recall."""
    ensure_growth_schema(connection)
    scope_key, _ = normalize_scope(scope)
    instant=_now(now)
    rows=connection.execute("""SELECT candidate_id,COALESCE(last_mention_at,created_at),decay_weight
        FROM growth_candidates WHERE scope_key=? AND state='retained' AND protected=0 AND commitment=0
          AND kind<>'acquired_self'""",(scope_key,)).fetchall()
    updates=[]
    for candidate_id,last,old_weight in rows:
        weight=_effective_decay_weight(last,instant)
        if abs(weight-old_weight)>0.0001:
            updates.append((weight,candidate_id))
    connection.execute("BEGIN IMMEDIATE")
    try:
        for weight,candidate_id in updates:
            connection.execute("UPDATE growth_candidates SET decay_weight=? WHERE scope_key=? AND candidate_id=?",
                               (weight,scope_key,candidate_id))
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    dormant=[candidate_id for weight,candidate_id in updates if weight<DECAY_RECALL_THRESHOLD]
    return {"status":"decayed","updated":len(updates),"candidate_ids":[item[1] for item in updates],
            "dormant_candidate_ids":dormant,"recall_threshold":DECAY_RECALL_THRESHOLD}


def _effective_decay_weight(last_independent_evidence: str, now: str | datetime) -> float:
    """Half-life is 15 days after day 15; weight below .25 is dormant at day 45+."""
    age_days=max(0,(_now(now)-_now(last_independent_evidence)).total_seconds()/86400)
    if age_days<=DECAY_AFTER_DAYS:
        return 1.0
    return math.pow(0.5,(age_days-DECAY_AFTER_DAYS)/15.0)


def project_active_habits(connection: sqlite3.Connection, scope: dict[str, Any], *, query: str,
                          speaker_id: str, scene: str, now: str | datetime | None = None,
                          limit: int = MAX_ORDINARY_PER_CALL, request_id: str | None = None) -> list[dict[str, Any]]:
    """Return only explicitly query-matching applicable habits; never load the whole store."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='growth_candidates'").fetchone():
        return []
    scope_key, _ = normalize_scope(scope)
    if not isinstance(query,str) or not query.strip() or len(query)>500 or not isinstance(speaker_id,str) or not speaker_id:
        raise GrowthStoreError("query_invalid")
    if not isinstance(scene,str) or not scene:
        raise GrowthStoreError("scene_invalid")
    if type(limit) is not int or not 1 <= limit <= MAX_ORDINARY_PER_CALL:
        raise GrowthStoreError("limit_invalid")
    stamp=_stamp(now)
    if request_id is None:
        request_id=hashlib.sha256(f"{stamp[:10]}\0{speaker_id}\0{scene}\0{query}".encode("utf-8")).hexdigest()[:32]
    if not isinstance(request_id,str) or not request_id or len(request_id)>200:
        raise GrowthStoreError("request_id_invalid")
    # Candidate search is constrained by state and scope before applicability checks.
    rows=connection.execute("""SELECT candidate_id,summary,kind,applicability_json,metadata_json,protected,
        decay_weight,review_required,dependency_ids_json,state,use_count,trial_deadline,commitment,
        COALESCE(last_mention_at,created_at) FROM growth_candidates
        WHERE scope_key=? AND state IN ('trial','retained') ORDER BY protected DESC,decay_weight DESC,
        mention_count DESC,updated_at DESC LIMIT 250""",(scope_key,)).fetchall()
    result=[]
    for row in rows:
        candidate_id,summary,kind,app_json,meta_json,protected,weight,needs_review,deps_json,state,use_count,deadline,commitment,last_evidence=row
        # Acquired self states have a separate bounded reader and must not also
        # enter the legacy cue-matched habit channel.
        if kind == "acquired_self":
            continue
        if needs_review:
            continue
        applicability=json.loads(app_json); metadata=json.loads(meta_json); dependencies=json.loads(deps_json)
        if state == "trial" and (use_count >= TRIAL_USES or (deadline and _now(stamp) >= _now(deadline))):
            continue
        try:
            base_source={"event_id":metadata["source_event_id"],"source_hash":metadata["source_hash"]}
            _validate_source(connection,scope_key,base_source["event_id"],base_source["source_hash"])
            evidence_refs=metadata.get("evidence_refs",[])
            if not isinstance(evidence_refs,list) or len(evidence_refs)>6:
                continue
            for ref in evidence_refs:
                if not isinstance(ref,dict) or set(ref)!={"event_id","source_hash"}:
                    raise GrowthStoreError("evidence_refs_invalid")
                _validate_source(connection,scope_key,ref["event_id"],ref["source_hash"])
        except (KeyError, GrowthStoreError):
            continue
        if any((dep:=get_candidate(connection,scope,dependency,read_only=True)) is None or dep['state']!='retained' or dep['review_required'] for dependency in dependencies):
            continue
        effective_weight=1.0 if protected or commitment else _effective_decay_weight(last_evidence,stamp)
        if not (protected or commitment) and effective_weight<DECAY_RECALL_THRESHOLD:
            continue
        speakers=applicability.get("speaker_ids")
        scenes=applicability.get("scenes")
        cues=applicability.get("trigger_terms")
        if speakers is not None and speaker_id not in speakers:
            continue
        if scenes is not None and scene not in scenes:
            continue
        if not isinstance(cues,list) or not cues or not any(isinstance(cue,str) and cue.casefold() in query.casefold() for cue in cues):
            continue
        current_revision=connection.execute("SELECT revision FROM growth_candidates WHERE scope_key=? AND candidate_id=?",
                                            (scope_key,candidate_id)).fetchone()
        if current_revision is None:
            continue
        result.append({"candidate_id":candidate_id,"revision":current_revision[0],"summary":summary,"kind":kind,"applicability":applicability,
                       "protected":bool(protected),"commitment":bool(commitment),"decay_weight":effective_weight,
                       "recall_threshold":DECAY_RECALL_THRESHOLD,"source_event_id":metadata.get("source_event_id")})
    protected_items=[item for item in result if item["protected"]]
    ordinary=[item for item in result if not item["protected"]]
    selected=(protected_items+ordinary)[:limit]
    return selected


_SELF_DIMENSIONS = {"understanding", "preference", "expression"}
_SELF_STABILITIES = {"tentative", "established"}
_SELF_VISIBILITIES = {"source_scope", "persona"}
_SELF_APPLICABILITY_FIELDS = {"situations", "speaker_classes", "include_cues", "exclude_cues"}


def _validate_acquired_self_proposal(proposal: Any) -> dict[str, Any]:
    fields = {"dimension", "statement", "previous_understanding", "applicability",
              "counterevidence", "visibility", "stability"}
    if not isinstance(proposal, dict) or set(proposal) != fields:
        raise GrowthStoreError("acquired_self_proposal_invalid")
    dimension = proposal["dimension"]
    statement = proposal["statement"]
    previous = proposal["previous_understanding"]
    counterevidence = proposal["counterevidence"]
    visibility = proposal["visibility"]
    stability = proposal["stability"]
    applicability = proposal["applicability"]
    if dimension not in _SELF_DIMENSIONS:
        raise GrowthStoreError("acquired_self_dimension_invalid")
    if not isinstance(statement, str) or not statement.strip() or len(statement) > MAX_ACQUIRED_SELF_STATEMENT:
        raise GrowthStoreError("acquired_self_statement_invalid")
    if previous is not None and (not isinstance(previous, str) or len(previous) > MAX_ACQUIRED_SELF_STATEMENT):
        raise GrowthStoreError("acquired_self_previous_invalid")
    if counterevidence is not None and (not isinstance(counterevidence, str) or len(counterevidence) > 500):
        raise GrowthStoreError("acquired_self_counterevidence_invalid")
    if visibility not in _SELF_VISIBILITIES or stability not in _SELF_STABILITIES:
        raise GrowthStoreError("acquired_self_classification_invalid")
    if not isinstance(applicability, dict) or set(applicability) - _SELF_APPLICABILITY_FIELDS:
        raise GrowthStoreError("acquired_self_applicability_invalid")
    normalized_applicability = {}
    for key in sorted(_SELF_APPLICABILITY_FIELDS):
        values = applicability.get(key, [])
        if (not isinstance(values, list) or len(values) > 6
                or any(not isinstance(value, str) or not value.strip() or len(value) > 80
                       or any(ord(char) < 32 for char in value) for value in values)):
            raise GrowthStoreError("acquired_self_applicability_invalid")
        normalized_applicability[key] = list(dict.fromkeys(value.strip() for value in values))
    if len(_json(normalized_applicability)) > 1200:
        raise GrowthStoreError("acquired_self_applicability_invalid")
    return {"dimension": dimension, "statement": statement.strip(),
            "previous_understanding": previous.strip() if isinstance(previous, str) else None,
            "applicability": normalized_applicability,
            "counterevidence": counterevidence.strip() if isinstance(counterevidence, str) else None,
            "visibility": visibility, "stability": stability}


def persist_acquired_self(connection: sqlite3.Connection, scope: dict[str, Any], *,
                          source_event_id: str, source_hash: str,
                          evidence_refs: list[dict[str, str]], proposal: dict[str, Any],
                          state_id: str | None = None, expected_revision: int | None = None,
                          persona_visibility_verified: bool = False,
                          role_card_sha256: str | None = None,
                          sharing_policy: str | None = None,
                          now: str | datetime | None = None) -> dict[str, Any]:
    """Persist one validated personal-state revision in the existing growth tables.

    The caller must bind the proposal to real, same-scope source records first.
    `persona_visibility_verified` records host authorization for derived self
    under the current sharing policy. It is not proof that a source was public;
    semantic abstraction belongs to reflection and original facts stay scoped.
    """
    if not SELF_GROWTH_RELEASED:
        raise GrowthStoreError("acquired_self_not_released")
    if role_card_sha256 is not None and (not isinstance(role_card_sha256, str)
            or not re.fullmatch(r"[a-f0-9]{64}", role_card_sha256)):
        raise GrowthStoreError("acquired_self_role_hash_invalid")
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("connection must be sqlite3.Connection")
    scope_key, _ = normalize_scope(scope)
    state = _validate_acquired_self_proposal(proposal)
    if state["visibility"] == "persona" and (sharing_policy != "nai-derived-self-v1"
            or state["dimension"] not in {"understanding", "preference", "expression"}):
        raise GrowthStoreError("acquired_self_sharing_policy_invalid")
    if type(persona_visibility_verified) is not bool:
        raise GrowthStoreError("acquired_self_visibility_invalid")
    if state["visibility"] == "persona" and not persona_visibility_verified:
        raise GrowthStoreError("acquired_self_visibility_unverified")
    if (not isinstance(evidence_refs, list) or not 1 <= len(evidence_refs) <= MAX_ACQUIRED_SELF_EVIDENCE
            or any(not isinstance(ref, dict) or set(ref) != {"event_id", "source_hash"}
                   or not isinstance(ref["event_id"], str) or not ref["event_id"]
                   or not isinstance(ref["source_hash"], str) or not ref["source_hash"]
                   for ref in evidence_refs)):
        raise GrowthStoreError("acquired_self_evidence_invalid")
    normalized_refs = []
    seen_refs = set()
    for ref in evidence_refs:
        identity = (ref["event_id"], ref["source_hash"])
        if identity in seen_refs:
            raise GrowthStoreError("acquired_self_evidence_invalid")
        _validate_source(connection, scope_key, *identity)
        normalized_refs.append({"event_id": identity[0], "source_hash": identity[1]})
        seen_refs.add(identity)
    if (source_event_id, source_hash) not in seen_refs:
        raise GrowthStoreError("acquired_self_primary_source_invalid")
    if (state_id is None) != (expected_revision is None):
        raise GrowthStoreError("acquired_self_revision_shape_invalid")
    if state_id is not None and (not isinstance(state_id, str) or not re.fullmatch(r"[a-f0-9]{32}", state_id)
                                 or type(expected_revision) is not int or expected_revision < 1):
        raise GrowthStoreError("acquired_self_revision_shape_invalid")
    stamp = _now(now).isoformat().replace("+00:00", "Z")
    primary_event = _validate_source(connection, scope_key, source_event_id, source_hash)
    if primary_event.get("occurred_at") and _now(stamp) < _now(primary_event["occurred_at"]):
        raise GrowthStoreError("proposal_before_source")
    if state_id is None:
        state_id = hashlib.sha256(
            f"acquired-self\0{scope_key}\0{state['dimension']}\0{source_event_id}\0{source_hash}\0{state['statement']}".encode("utf-8")
        ).hexdigest()[:32]
    ensure_growth_schema(connection)
    connection.execute("BEGIN IMMEDIATE")
    try:
        row = _read_candidate(connection, scope_key, state_id)
        if row is None:
            if expected_revision is not None or state["previous_understanding"] is not None:
                raise GrowthStoreError("acquired_self_initial_revision_invalid")
            self_state = {key: state[key] for key in state}
            self_state["persona_visibility_verified"] = persona_visibility_verified
            self_state["sharing_policy"] = sharing_policy
            metadata = {"actor_id": "nai", "source_plugin": "acquired_self",
                        "source_event_kind": primary_event.get("event_kind"),
                        "source_event_id": source_event_id, "source_hash": source_hash,
                        "evidence_refs": [ref for ref in normalized_refs if ref["event_id"] != source_event_id],
                        "semantic_kind": "acquired_self", "reflection_kind": "acquired_self",
                        "self_state": self_state}
            if role_card_sha256 is not None:
                metadata["role_card_sha256"] = role_card_sha256
            stored_state = "trial" if state["stability"] == "tentative" else "retained"
            if stored_state == "retained" and len({ref["event_id"] for ref in normalized_refs}) < 2:
                raise GrowthStoreError("acquired_self_established_needs_independent_evidence")
            trial_started = stamp if stored_state == "trial" else None
            trial_deadline = None  # Tentative self is revisable, not a seven-day trial.
            connection.execute("""INSERT INTO growth_candidates(scope_key,candidate_id,source_event_id,source_hash,
                revision,summary,kind,applicability_json,metadata_json,state,protected,protection_reason,
                created_at,updated_at,trial_started_at,trial_deadline,use_count,mention_count,last_mention_at,
                review_required,dependency_ids_json,decay_weight,commitment)
                VALUES(?,?,?,?,1,?,'acquired_self',?,?,?,0,'',?,?,?,?,0,0,NULL,0,'[]',1.0,0)""",
                (scope_key,state_id,source_event_id,source_hash,state["statement"],_json(state["applicability"]),
                 _json(metadata),stored_state,stamp,stamp,trial_started,trial_deadline))
            created = _read_candidate(connection, scope_key, state_id)
            connection.execute("INSERT INTO growth_revisions VALUES(?,?,?,?,?,?,?)",
                (scope_key,state_id,1,"acquired_self_create","reflection",_json(_revision_snapshot(created)),stamp))
            connection.execute("COMMIT")
            return {"status": "created", "state_id": state_id, "revision": 1, "state": stored_state}

        if row[3] != "acquired_self":
            raise GrowthStoreError("acquired_self_id_conflict")
        current_snapshot = _revision_snapshot(row)
        try:
            metadata = json.loads(row[5])
            current_self = metadata["self_state"]
            current_refs = [{"event_id": metadata["source_event_id"],
                             "source_hash": metadata["source_hash"]}]
            current_refs.extend(metadata.get("evidence_refs", []))
        except (TypeError, KeyError, json.JSONDecodeError) as exc:
            raise GrowthStoreError("acquired_self_state_invalid") from exc
        new_refs_present = all(ref in current_refs for ref in normalized_refs)
        comparable = {key: state[key] for key in state if key != "previous_understanding"}
        current_comparable = {key: current_self.get(key) for key in comparable}
        if new_refs_present:
            if comparable == current_comparable:
                connection.execute("COMMIT")
                return {"status": "duplicate", "state_id": state_id, "revision": row[1], "state": row[6]}
            raise GrowthStoreError("acquired_self_source_replay_conflict")
        if row[1] != expected_revision:
            raise GrowthStoreError("revision_conflict")
        if state["previous_understanding"] != row[2]:
            raise GrowthStoreError("acquired_self_previous_mismatch")
        if row[6] not in {"trial", "retained"}:
            raise GrowthStoreError("acquired_self_not_active")
        merged_refs = list(current_refs)
        merged_ids = {(ref["event_id"], ref["source_hash"]) for ref in merged_refs}
        for ref in normalized_refs:
            identity = (ref["event_id"], ref["source_hash"])
            if identity not in merged_ids:
                merged_refs.append(ref)
                merged_ids.add(identity)
        if len(merged_refs) > MAX_ACQUIRED_SELF_EVIDENCE:
            raise GrowthStoreError("acquired_self_evidence_invalid")
        new_revision = row[1] + 1
        new_self = {key: state[key] for key in state}
        new_self["persona_visibility_verified"] = persona_visibility_verified
        new_self["sharing_policy"] = sharing_policy
        metadata["self_state"] = new_self
        if role_card_sha256 is not None:
            metadata["role_card_sha256"] = role_card_sha256
        metadata["evidence_refs"] = [ref for ref in merged_refs if ref["event_id"] != metadata["source_event_id"]]
        stored_state = "trial" if state["stability"] == "tentative" else "retained"
        if stored_state == "retained" and len({ref["event_id"] for ref in merged_refs}) < 2:
            raise GrowthStoreError("acquired_self_established_needs_independent_evidence")
        trial_started = stamp if stored_state == "trial" else row[9]
        trial_deadline = None  # Self revisions remain available until corrected or withdrawn.
        connection.execute("""UPDATE growth_candidates SET revision=?,summary=?,applicability_json=?,metadata_json=?,
            state=?,updated_at=?,trial_started_at=?,trial_deadline=?,use_count=0,review_required=0
            WHERE scope_key=? AND candidate_id=?""",
            (new_revision,state["statement"],_json(state["applicability"]),_json(metadata),stored_state,stamp,
             trial_started,trial_deadline,scope_key,state_id))
        updated = _read_candidate(connection, scope_key, state_id)
        connection.execute("INSERT INTO growth_revisions VALUES(?,?,?,?,?,?,?)",
            (scope_key,state_id,new_revision,"acquired_self_revise","reflection",_json(_revision_snapshot(updated)),stamp))
        connection.execute("COMMIT")
        return {"status": "updated", "state_id": state_id, "revision": new_revision, "state": stored_state}
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def read_acquired_self(root: str | Path, *, target_scope: dict[str, Any],
                       authorized_source_scopes: list[dict[str, Any]], situation: str,
                       speaker_class: str | None = None, max_chars: int = MAX_ACQUIRED_SELF_JSON,
                       limit: int = MAX_ACQUIRED_SELF_ITEMS) -> dict[str, Any]:
    """Read a bounded self-state projection from explicitly authorized source scopes.

    This function is read-only: it never ensures/creates schema. Cross-scope rows
    are included only when stored as verified persona-visible states.
    """
    if (not isinstance(situation, str) or not situation.strip()
            or (speaker_class is not None and (not isinstance(speaker_class, str) or len(speaker_class) > 80))
            or type(max_chars) is not int or not 100 <= max_chars <= MAX_ACQUIRED_SELF_JSON
            or type(limit) is not int or not 1 <= limit <= MAX_ACQUIRED_SELF_ITEMS):
        raise GrowthStoreError("acquired_self_read_invalid")
    situation = situation.strip()[:500]
    target_key, target_json = normalize_scope(target_scope)
    target_norm = json.loads(target_json)
    if not isinstance(authorized_source_scopes, list) or not 1 <= len(authorized_source_scopes) <= 12:
        raise GrowthStoreError("acquired_self_source_scopes_invalid")
    source_scopes: dict[str, dict[str, Any]] = {}
    for raw_scope in authorized_source_scopes:
        key, encoded = normalize_scope(raw_scope)
        normalized = json.loads(encoded)
        if normalized["personaId"] != target_norm["personaId"]:
            raise GrowthStoreError("acquired_self_persona_mismatch")
        source_scopes[key] = normalized
    if target_key not in source_scopes:
        raise GrowthStoreError("acquired_self_target_scope_unavailable")
    try:
        connection = open_growth_store(root)
    except (OSError, sqlite3.Error, GrowthStoreError, ValueError):
        return {"status": "unavailable", "revision": hashlib.sha256(b"[]").hexdigest(), "items": []}
    try:
        connection.execute("PRAGMA query_only=ON")
        if (not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='growth_candidates'").fetchone()
                or not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='growth_revisions'").fetchone()):
            return {"status": "unavailable", "revision": hashlib.sha256(b"[]").hexdigest(), "items": []}
        gathered = []
        for scope_key, source_scope in source_scopes.items():
            candidates = list_candidates(connection, source_scope, limit=200, read_only=True)
            for item in candidates:
                if item.get("kind") != "acquired_self" or item.get("state") not in {"trial", "retained"}:
                    continue
                if item.get("review_required"):
                    continue
                metadata = item.get("metadata")
                self_state = metadata.get("self_state") if isinstance(metadata, dict) else None
                if not isinstance(self_state, dict):
                    continue
                try:
                    base_event_id = metadata["source_event_id"]
                    base_hash = metadata["source_hash"]
                    _validate_source(connection, scope_key, base_event_id, base_hash)
                    evidence_refs = metadata.get("evidence_refs", [])
                    if not isinstance(evidence_refs, list) or len(evidence_refs) >= MAX_ACQUIRED_SELF_EVIDENCE:
                        continue
                    for ref in evidence_refs:
                        if not isinstance(ref, dict) or set(ref) != {"event_id", "source_hash"}:
                            raise GrowthStoreError("acquired_self_evidence_invalid")
                        _validate_source(connection, scope_key, ref["event_id"], ref["source_hash"])
                except (KeyError, TypeError, GrowthStoreError):
                    continue
                visibility = self_state.get("visibility")
                if visibility not in _SELF_VISIBILITIES:
                    continue
                if scope_key != target_key and (visibility != "persona" or self_state.get("persona_visibility_verified") is not True):
                    continue
                if visibility == "persona" and (self_state.get("persona_visibility_verified") is not True
                        or self_state.get("sharing_policy") != "nai-derived-self-v1"
                        or self_state.get("dimension") not in {"understanding", "preference", "expression"}):
                    continue
                if self_state.get("dimension") not in _SELF_DIMENSIONS or self_state.get("stability") not in _SELF_STABILITIES:
                    continue
                applicability = self_state.get("applicability")
                if not isinstance(applicability, dict):
                    continue
                speaker_classes = applicability.get("speaker_classes", [])
                if speaker_classes and speaker_class is not None and speaker_class not in speaker_classes:
                    continue
                situation_folded = situation.casefold()
                exclusions = applicability.get("exclude_cues", [])
                if any(cue.casefold() in situation_folded for cue in exclusions):
                    continue
                include_cues = applicability.get("include_cues", [])
                situation_tags = applicability.get("situations", [])
                relevance = sum(1 for cue in include_cues + situation_tags
                                if cue.casefold() in situation_folded)
                revision_row = connection.execute("""SELECT created_at FROM growth_revisions
                    WHERE scope_key=? AND candidate_id=? AND revision=?""",
                    (scope_key, item["candidate_id"], item["revision"])).fetchone()
                if revision_row is None:
                    continue
                item_out = {"state_id": item["candidate_id"], "revision": item["revision"],
                            "dimension": self_state["dimension"], "statement": item["summary"],
                            "applicability": applicability, "stability": self_state["stability"],
                            "visibility": visibility, "_relevance": relevance,
                            "_updated_at": revision_row[0]}
                gathered.append(item_out)
        # Prefer established and situation-matching states, then recent revisions.
        gathered.sort(key=lambda item: (item["stability"] == "established", item["_relevance"],
                                        item["_updated_at"]), reverse=True)
        items = []
        for item in gathered:
            if any(existing["state_id"] == item["state_id"] and existing["revision"] >= item["revision"]
                   for existing in items):
                continue
            public_item = {key: item[key] for key in ("state_id", "revision", "dimension", "statement",
                                                       "applicability", "stability", "visibility")}
            if len(items) >= limit:
                continue
            candidate_items = items + [public_item]
            canonical = _json({"status": "ok", "persona_id": target_norm["personaId"],
                               "revision": "0" * 64, "items": candidate_items})
            if len(canonical) > max_chars:
                continue
            items = candidate_items
        items.sort(key=lambda item: (item["dimension"], item["state_id"]))
        digest = hashlib.sha256(_json(items).encode("utf-8")).hexdigest()
        result = {"status": "ok", "persona_id": target_norm["personaId"], "revision": digest, "items": items}
        # Whole-response budget includes status/persona/revision/items. Never truncate a state.
        while items and len(_json(result)) > max_chars:
            items.pop()
            digest = hashlib.sha256(_json(items).encode("utf-8")).hexdigest()
            result = {"status": "ok", "persona_id": target_norm["personaId"], "revision": digest, "items": items}
        return result
    finally:
        connection.close()

