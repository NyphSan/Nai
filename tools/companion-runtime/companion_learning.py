"""Small, scope-bound learning store sharing the companion catalog database."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


MAX_OBSERVATIONS = 256
MAX_ENTRIES = 2000
MAX_EVIDENCE = 20
_SCOPE_FIELDS = ("personaId", "sessionId", "kind", "conversationId", "botId")
_STATES = {"candidate", "confirmed", "rejected"}
_EXPERIENCE_KINDS = {"chat", "tool_result", "exploration", "desktop"}
_EXPERIENCE_EVENT_FIELDS = {"event_id", "source_hash", "occurred_at", "actor_id", "event_kind", "facts", "outcome"}
_EXPERIENCE_OPTIONAL_FIELDS = {"interaction", "tool_method"}
_DRAWING_METHOD_GUIDANCE = {
    "recovered_original": {
        "applicability": "当前回合看不到原生附图，原任务仍有可核验原图。",
        "method": "在当前任务检查原件可用性，恢复同一原图，再按当前图可见细节复验。原件损坏时停止。",
    },
    "native_attachment": {
        "applicability": "当前回合已实际附上这个任务的原生图像。",
        "method": "用眼前实际可见细节直接复验当前任务原图，避免多做一次恢复。",
    },
}


class _Refused(Exception):
    def __init__(self, code: str, **details: Any):
        self.code = code
        self.details = details


def _catalog():
    path = Path(__file__).with_name("companion_memory_catalog.py")
    spec = importlib.util.spec_from_file_location("_learning_catalog", path)
    if spec is None or spec.loader is None:
        raise _Refused("storage_unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_experience_module(name):
    source = Path(__file__).with_name(f"companion_experience_{name}.py")
    spec = importlib.util.spec_from_file_location(f"_companion_experience_{name}", source)
    if spec is None or spec.loader is None:
        raise _Refused("experience_query_unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _experience_query_module():
    return _load_experience_module("query")


def _search_experiences(connection, scope_keys, query, requester_ids=None):
    module = _experience_query_module()
    return module.search_experience_candidates(connection, scope_keys, query[:module.MAX_QUERY_CHARS],requester_ids=requester_ids)


def read_authorized_experiences(root: Path, scopes: list[dict], query: str, *, semantic_rank=None,
                                semantic_expand=None, include_index=False):
    catalog = _catalog()
    database = catalog._database_path(Path(root), create=False)
    if database.is_symlink() or not database.is_file():
        return {"experiences":[],"index":{"status":"empty","current":0,"indexed":0}} if include_index else []
    keys = []
    requester_ids = {}
    conn = catalog._connect_readonly(database)
    try:
        for scope in scopes:
            key, encoded = _normalize_scope(scope)
            _validate_catalog_scope(conn, encoded)
            keys.append(key)
            requester_ids[key] = "owner" if scope["kind"]=="desktop" else scope["conversationId"]
        module = _experience_query_module()
        health = module.experience_projection_health(conn,keys) if include_index else None
        if semantic_rank is None:
            results = _search_experiences(conn, keys, query[:300],requester_ids)
            return {"experiences":results,"index":health} if include_index else results
        query = query[:module.MAX_QUERY_CHARS]
        pool = module.load_experience_recall_pool(conn, keys, query, requester_ids=requester_ids)
    finally:
        conn.close()
    if semantic_expand and pool and all(row.get("retrieval") == "recent_complement" for row in pool):
        terms = semantic_expand(query)
        if terms:
            conn = catalog._connect_readonly(database)
            try:
                pool = module.load_experience_recall_pool(conn, keys, query, semantic_terms=terms,requester_ids=requester_ids)
            finally:
                conn.close()
    if not pool:
        return {"experiences":[],"index":health} if include_index else []
    results = module.select_reranked_experiences(pool, {"selections": semantic_rank(query,pool)})
    return {"experiences":results,"index":health} if include_index else results


def _bounded(value: Any, limit: int, *, required: bool = True, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (required and not allow_empty and not value.strip()) or len(value) > limit:
        raise _Refused("invalid_input")
    return value if allow_empty else value.strip()


def _normalize_scope(scope: Any) -> tuple[str, str]:
    if not isinstance(scope, dict) or set(scope) != set(_SCOPE_FIELDS):
        raise _Refused("scope_invalid")
    normalized = {}
    for field in _SCOPE_FIELDS:
        normalized[field] = _bounded(scope[field], 200)
    if normalized["personaId"] != "wakaba_mutsumi" or normalized["kind"] not in {"group", "private", "desktop"}:
        raise _Refused("scope_invalid")
    encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest(), encoded


def _only_fields(payload: dict[str, Any], allowed: set[str]) -> None:
    if set(payload) - allowed:
        raise _Refused("invalid_input")


def _schema(connection: sqlite3.Connection, include_experience: bool = False) -> None:
    expected = {
        "learning_scopes": {"scope_key", "scope_json"},
        "learning_observations": {"scope_key", "source_id", "digest", "sender_id", "text", "observed_at"},
        "learning_entries": {"scope_key", "entry_id", "kind", "key", "meaning", "state", "evidence_json", "updated_at"},
        "learning_history": {"scope_key", "action_id", "payload_hash", "entry_id", "event_json", "created_at"},
    }
    experience_expected = {
        "experience_events": {"scope_key", "event_id", "source_hash", "payload_hash", "event_json", "state", "settle_hash", "candidate_id", "created_at", "settled_at"},
        "experience_candidates": {"scope_key", "candidate_id", "event_id", "source_hash", "summary", "feeling", "revision", "created_at", "state", "supersedes_candidate_id", "audit_json"},
    }
    legacy_candidate_columns = {"scope_key", "candidate_id", "event_id", "source_hash", "summary", "feeling", "revision", "created_at"}
    present = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    found = present & set(expected)
    if found and found != set(expected):
        raise _Refused("learning_schema_incompatible")
    if present & set(experience_expected) and (present & set(experience_expected)) != set(experience_expected):
        raise _Refused("learning_schema_incompatible")
    check = {**expected, **{name:columns for name,columns in experience_expected.items() if name in present}}
    if found:
        for table, columns in check.items():
            actual = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            if table == "experience_candidates" and actual == legacy_candidate_columns:
                continue
            if actual != columns:
                raise _Refused("learning_schema_incompatible")
    connection.execute("CREATE TABLE IF NOT EXISTS learning_scopes(scope_key TEXT PRIMARY KEY, scope_json TEXT NOT NULL)")
    connection.execute("""CREATE TABLE IF NOT EXISTS learning_observations(
        scope_key TEXT NOT NULL, source_id TEXT NOT NULL, digest TEXT NOT NULL,
        sender_id TEXT NOT NULL, text TEXT NOT NULL, observed_at TEXT NOT NULL,
        PRIMARY KEY(scope_key,source_id), FOREIGN KEY(scope_key) REFERENCES learning_scopes(scope_key))""")
    connection.execute("""CREATE TABLE IF NOT EXISTS learning_entries(
        scope_key TEXT NOT NULL, entry_id TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,
        meaning TEXT NOT NULL, state TEXT NOT NULL, evidence_json TEXT NOT NULL,
        updated_at TEXT NOT NULL, PRIMARY KEY(scope_key,entry_id),
        FOREIGN KEY(scope_key) REFERENCES learning_scopes(scope_key))""")
    connection.execute("""CREATE TABLE IF NOT EXISTS learning_history(
        scope_key TEXT NOT NULL, action_id TEXT NOT NULL, payload_hash TEXT NOT NULL,
        entry_id TEXT, event_json TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(scope_key,action_id), FOREIGN KEY(scope_key) REFERENCES learning_scopes(scope_key))""")
    if include_experience:
      connection.execute("""CREATE TABLE IF NOT EXISTS experience_events(
        scope_key TEXT NOT NULL, event_id TEXT NOT NULL, source_hash TEXT NOT NULL,
        payload_hash TEXT NOT NULL, event_json TEXT NOT NULL, state TEXT NOT NULL,
        settle_hash TEXT, candidate_id TEXT, created_at TEXT NOT NULL, settled_at TEXT,
        PRIMARY KEY(scope_key,event_id), FOREIGN KEY(scope_key) REFERENCES learning_scopes(scope_key))""")
      connection.execute("""CREATE TABLE IF NOT EXISTS experience_candidates(
        scope_key TEXT NOT NULL, candidate_id TEXT NOT NULL, event_id TEXT NOT NULL,
        source_hash TEXT NOT NULL, summary TEXT NOT NULL, feeling TEXT NOT NULL,
        revision INTEGER NOT NULL, created_at TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'current', supersedes_candidate_id TEXT, audit_json TEXT NOT NULL DEFAULT '{}',
        PRIMARY KEY(scope_key,candidate_id), UNIQUE(scope_key,event_id),
        FOREIGN KEY(scope_key) REFERENCES learning_scopes(scope_key))""")
      candidate_columns = {row[1] for row in connection.execute("PRAGMA table_info(experience_candidates)")}
      for name, declaration in (("state", "TEXT NOT NULL DEFAULT 'current'"),
                                ("supersedes_candidate_id", "TEXT"),
                                ("audit_json", "TEXT NOT NULL DEFAULT '{}'")):
          if name not in candidate_columns:
              connection.execute(f"ALTER TABLE experience_candidates ADD COLUMN {name} {declaration}")
      _load_experience_module("projection").ensure_projection_schema(connection)


def _validate_catalog_scope(connection: sqlite3.Connection, scope_json: str) -> None:
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if tables - {"meta", "sources", "claims", "learning_scopes", "learning_observations", "learning_entries", "learning_history", "experience_events", "experience_candidates", "experience_retrieval_projection", "desktop_chat_turns", "sqlite_sequence",
                 "growth_candidates", "growth_revisions", "growth_mentions", "growth_daily_projection", "growth_curation_runs",
                 "companion_owner_feedback", "companion_owner_feedback_revisions",
                 "companion_owner_feedback_trials", "companion_owner_feedback_trial_assemblies",
                 "companion_owner_feedback_reviews", "companion_owner_feedback_review_observations",
                 "companion_owner_feedback_review_comparisons", "companion_owner_feedback_review_assemblies",
                 "companion_daily_learning", "companion_daily_learning_attempts", "companion_learning_usage_events",
                 "companion_learning_agenda", "companion_own_questions", "companion_own_question_history"}:
        raise _Refused("catalog_incompatible")
    scope = json.loads(scope_json)
    legacy = {"meta", "sources", "claims"} & tables
    if "meta" in legacy:
        rows = connection.execute("SELECT value FROM meta WHERE key='thread_id'").fetchall()
        if len(rows) != 1 or not isinstance(rows[0][0], str) or not rows[0][0]:
            raise _Refused("catalog_incompatible")
        if rows[0][0] != scope["sessionId"]:
            raise _Refused("scope_mismatch")
    elif {"sources", "claims"} & legacy:
        raise _Refused("catalog_incompatible")
    

def _ensure_scope(connection: sqlite3.Connection, scope_key: str, scope_json: str) -> None:
    _validate_catalog_scope(connection, scope_json)
    existing = connection.execute("SELECT scope_json FROM learning_scopes WHERE scope_key=?", (scope_key,)).fetchone()
    if existing is not None and existing[0] != scope_json:
        raise _Refused("scope_mismatch")
    connection.execute("INSERT OR IGNORE INTO learning_scopes(scope_key,scope_json) VALUES(?,?)", (scope_key, scope_json))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _excerpt(text: str, key: str = "") -> str:
    if key:
        at = text.casefold().find(key.casefold())
        if at >= 0:
            start = max(0, at - 24)
            return text[start:start + 80]
    return text[:80]


def _tokens(value: str) -> set[str]:
    return {part.casefold() for part in re.findall(r"[\w\u3400-\u9fff]+", value) if len(part) > 1}


def _related(query: str, key: str, meaning: str) -> int:
    q = _tokens(query)
    if not q:
        return 0
    body = _tokens(key + " " + meaning)
    score = len(q & body)
    if key.casefold() in query.casefold() or query.strip().casefold() in key.casefold():
        score += 3
    if query.strip().casefold() in (key + " " + meaning).casefold():
        score += 2
    return score


def _has_experience_events(connection: sqlite3.Connection) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='experience_events'").fetchone() is not None


def _forgotten_digest(connection: sqlite3.Connection, scope_key: str, digest: str) -> bool:
    return _has_experience_events(connection) and connection.execute(
        "SELECT 1 FROM experience_events WHERE scope_key=? AND source_hash=? AND state='forgotten' LIMIT 1",
        (scope_key, digest),
    ).fetchone() is not None


def _evidence(connection: sqlite3.Connection, scope_key: str, source_ids: list[str], key: str = "") -> list[dict[str, str]]:
    if not isinstance(source_ids, list) or not 1 <= len(source_ids) <= 3:
        raise _Refused("evidence_invalid")
    if any(not isinstance(item, str) or not item or len(item) > 200 for item in source_ids) or len(set(source_ids)) != len(source_ids):
        raise _Refused("evidence_invalid")
    result = []
    for source_id in source_ids:
        row = connection.execute("SELECT text,sender_id,digest FROM learning_observations WHERE scope_key=? AND source_id=?", (scope_key, source_id)).fetchone()
        if row is None:
            raise _Refused("evidence_missing")
        if _forgotten_digest(connection, scope_key, row[2]):
            raise _Refused("experience_forgotten")
        text = row[0]
        if key and key.casefold() not in text.casefold():
            raise _Refused("slang_not_in_evidence")
        result.append({"source_id": source_id, "sender_id": row[1], "digest": row[2], "excerpt": _excerpt(text, key)})
    return result


def _read_entries(connection: sqlite3.Connection, scope_key: str, query: str = "") -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT entry_id,kind,key,meaning,state,evidence_json,updated_at FROM learning_entries WHERE scope_key=? AND kind IN ('slang','fact') AND state IN ('candidate','confirmed')",
        (scope_key,),
    ).fetchall()
    entries = []
    for row in rows:
        score = _related(query, row[2], row[3]) if query else 1
        if score:
            evidence = json.loads(row[5])[-3:]
            entries.append((score, {"entry_id": row[0], "kind": row[1], "key": row[2], "meaning": row[3],
                                    "status": row[4], "evidence": evidence, "updated_at": row[6]}))
    entries.sort(key=lambda item: (item[0], item[1]["updated_at"]), reverse=True)
    selected = []
    size = 0
    for _, entry in entries:
        rendered = json.dumps(entry, ensure_ascii=False)
        if len(selected) >= 8:
            break
        if size + len(rendered) > 1800:
            continue
        selected.append(entry)
        size += len(rendered)
    return selected


def _status(connection: sqlite3.Connection, scope_key: str) -> dict[str, Any]:
    states = {row[0]: row[1] for row in connection.execute(
        "SELECT state,COUNT(*) FROM learning_entries WHERE scope_key=? GROUP BY state", (scope_key,))}
    observations = connection.execute("SELECT COUNT(*) FROM learning_observations WHERE scope_key=?", (scope_key,)).fetchone()[0]
    result = {"status": "ok", "counts": {state: states.get(state, 0) for state in sorted(_STATES)},
              "observations": observations, "error_count": 0}
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='experience_events'").fetchone():
        result["experience"] = {state: count for state, count in connection.execute(
            "SELECT state,COUNT(*) FROM experience_events WHERE scope_key=? GROUP BY state", (scope_key,))}
        result["experience_settlements"] = {reason: count for reason, count in connection.execute("""
            SELECT COALESCE(json_extract(event_json,'$.settlement_reason'),'historical_reason_unavailable'),COUNT(*)
            FROM experience_events WHERE scope_key=? AND state='settled' GROUP BY 1""", (scope_key,))}
    return result


def _apply_observed_correction(connection, scope_key, event_id, source_hash):
    row = connection.execute("SELECT event_json,state FROM experience_events WHERE scope_key=? AND event_id=?",
                             (scope_key,event_id)).fetchone()
    if not row or row[1] not in {"queued","review"}:
        return None
    event = json.loads(row[0])
    if event.get("event_kind") not in {"chat","desktop"}:
        return None
    facts = event.get("facts","").strip()
    name = re.fullmatch(r"(?:还是|改成|以后)叫我([^，。！？\s]{1,20})[，,]\s*(?:以后)?别叫([^，。！？\s]{1,20}?)(?:了)?[。！!]?",facts)
    residence = re.fullmatch(r"我以前住([^，。！？\s]{1,20})[，,]\s*现在(?:搬到|住)([^，。！？\s]{1,20}?)(?:了)?[。！!]?",facts)
    if name:
        current, previous = name.groups()
        domain = r"(?:称呼|叫(?:我|对方))"
        summary = f"对方更正称呼为{current}。"
        cues = ["你现在应该怎么叫我","我希望你怎么称呼我"]
    elif residence:
        previous, current = residence.groups()
        domain = r"(?:居住|住在|住|搬到)"
        summary = f"对方现在住在{current}，以前住在{previous}。"
        cues = ["我现在住哪之前呢","我以前住哪","我现在的住处"]
    else:
        return None
    if current == previous:
        return None
    prior = connection.execute("""SELECT c.candidate_id,c.revision,c.summary,e.event_json
        FROM experience_candidates c JOIN experience_events e ON e.scope_key=c.scope_key AND e.event_id=c.event_id
        WHERE c.scope_key=? AND c.state='current' AND e.state='settled' AND e.event_id<>?
        AND instr(c.summary,?)>0 ORDER BY c.created_at DESC LIMIT 16""",(scope_key,event_id,previous)).fetchall()
    matches = []
    try:
        corrected_at = datetime.fromisoformat(event["occurred_at"].replace("Z","+00:00"))
    except (TypeError,ValueError,KeyError):
        return None
    if corrected_at.tzinfo is None:
        return None
    for candidate in prior:
        original = json.loads(candidate[3])
        if not re.search(domain,candidate[2]) or original.get("actor_id") != event.get("actor_id"):
            continue
        try:
            previous_at = datetime.fromisoformat(original["occurred_at"].replace("Z","+00:00"))
            if previous_at.tzinfo is not None and previous_at <= corrected_at:
                matches.append(candidate)
        except (TypeError,ValueError,KeyError):
            continue
    if len(matches)>1:
        return None
    if matches:
        target = matches[0]
        result = _experience(connection,scope_key,"experience_correct",{"candidate_id":target[0],
            "expected_revision":target[1],"correction_event_id":event_id,
            "correction_source_hash":source_hash,"replacement_summary":summary})
        connection.execute("""UPDATE experience_events SET event_json=json_set(event_json,'$.retrieval_cues',json(?),
            '$.organizer_version','rules-v1') WHERE scope_key=? AND event_id=?""",
            (json.dumps(cues,ensure_ascii=False),scope_key,event_id))
        _load_experience_module("projection").project_candidate(connection,scope_key,result["candidate_id"])
        return result
    return {"summary":summary,"retrieval_cues":cues}


def _validated_interaction(connection, scope_key, event, interaction):
    scope_row = connection.execute("SELECT scope_json FROM learning_scopes WHERE scope_key=?", (scope_key,)).fetchone()
    scope = json.loads(scope_row[0]) if scope_row else {}
    expected_visibility = {"private": "private", "group": "scope_only"}.get(scope.get("kind"))
    actor = event["actor_id"]
    if (event["event_kind"] != "chat" or event["outcome"] != "accepted" or not expected_visibility
            or actor in {"nai", scope.get("botId")}
            or scope.get("kind") == "private" and actor != scope.get("conversationId")
            or not isinstance(interaction, dict)
            or set(interaction) != {"kind", "participant_ids", "receipt_id", "visibility"}
            or interaction["kind"] != "message" or interaction["participant_ids"] != ["nai", actor]
            or interaction["visibility"] != expected_visibility):
        raise _Refused("interaction_source_invalid")
    return {**interaction, "receipt_id": _bounded(interaction["receipt_id"], 160)}


def _read_relationship_context(connection, scope_key, person_id, query):
    if not person_id or not query.strip() or not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='experience_candidates'").fetchone():
        return None
    from companion_relationship_projection import project_relationship_context

    rows = connection.execute("""SELECT e.event_id,e.source_hash,e.event_json,c.summary,c.revision
        FROM experience_events e JOIN experience_candidates c
          ON e.scope_key=c.scope_key AND e.event_id=c.event_id AND e.source_hash=c.source_hash
        WHERE e.scope_key=? AND e.state='settled' AND c.state='current'
          AND json_extract(e.event_json,'$.actor_id')=?
          AND json_type(e.event_json,'$.interaction')='object'
        ORDER BY e.created_at DESC LIMIT 12""", (scope_key, person_id)).fetchall()
    evidence = []
    for event_id, source_hash, event_json, summary, revision in rows:
        event = json.loads(event_json)
        interaction = event.get("interaction")
        try:
            verified = _validated_interaction(connection, scope_key, event, interaction)
        except _Refused:
            continue
        if not _related(query, summary, event["facts"][:500]):
            continue
        evidence.append({"scope_key": scope_key, "event_id": event_id, "actor_id": person_id,
            "occurred_at": event["occurred_at"], "facts": summary, "attribution": "direct",
            "visibility": verified["visibility"], "revision": revision,
            "interaction": {key: verified[key] for key in ("kind", "participant_ids")},
            "source_ref": {"scope_key": scope_key, "event_id": event_id, "source_hash": source_hash}})
    projected = project_relationship_context(evidence, scope_key=scope_key, person_id=person_id)
    by_id = {item["event_id"]: item["revision"] for item in evidence}
    interactions = [
        {key: row[key] for key in ("event_id", "source_hash", "occurred_at", "facts")}
        | {"revision": by_id[row["event_id"]]} for row in projected["evidence"][-2:]]
    current = _relationship_state(connection, scope_key, person_id)
    if not interactions and not current.get("meaning"):
        return None
    return {"status": "evidence", "interactions": interactions, "current": current}


def _read_tool_methods(connection, scope_key, capability):
    if capability != "drawing":
        raise _Refused("tool_capability_invalid")
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='experience_candidates'").fetchone():
        return []
    rows = connection.execute("""SELECT e.event_id,c.summary,c.revision,
        json_extract(e.event_json,'$.tool_method.mode'),json_extract(e.event_json,'$.tool_method.steps')
        FROM experience_events e JOIN experience_candidates c ON e.scope_key=c.scope_key
          AND e.event_id=c.event_id AND e.source_hash=c.source_hash AND e.candidate_id=c.candidate_id
        WHERE e.scope_key=? AND e.state='settled' AND c.state='current'
          AND json_extract(e.event_json,'$.actor_id')='nai'
          AND json_extract(e.event_json,'$.event_kind')='tool_result'
          AND json_extract(e.event_json,'$.tool_method.capability')=?
        ORDER BY c.created_at DESC,e.event_id DESC LIMIT 4""", (scope_key, capability)).fetchall()
    return [{"event_id": event_id, "summary": summary, "revision": revision, "mode": mode,
             "observed_steps": json.loads(steps) if steps else [],
             "tool_guidance": _DRAWING_METHOD_GUIDANCE[mode]}
            for event_id, summary, revision, mode, steps in rows if mode in _DRAWING_METHOD_GUIDANCE][:2]


def _validated_tool_method(event, method):
    if (event["event_kind"] != "tool_result" or event["actor_id"] != "nai" or event["outcome"] != "artifact_ready"
            or not isinstance(method, dict) or not {"capability", "mode"} <= set(method)
            or set(method) - {"capability", "mode", "steps"}
            or method["capability"] != "drawing" or not isinstance(method["mode"], str)
            or method["mode"] not in _DRAWING_METHOD_GUIDANCE):
        raise _Refused("tool_method_source_invalid")
    steps = method.get("steps", [])
    if not isinstance(steps, list) or len(steps) > 8:
        raise _Refused("tool_method_source_invalid")
    for step in steps:
        if (not isinstance(step, dict) or set(step) - {"operation", "status", "code"}
                or step.get("operation") not in ("check", "recover", "verify")
                or step.get("status") not in ("ok", "unavailable", "refused", "recorded", "duplicate")
                or "code" in step and (not isinstance(step["code"], str)
                                      or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", step["code"]))):
            raise _Refused("tool_method_source_invalid")
    return method


def _relationship_source(connection, scope_key, event_id, person_id):
    row = connection.execute("""SELECT e.source_hash,e.event_json,c.revision
        FROM experience_events e JOIN experience_candidates c
          ON e.scope_key=c.scope_key AND e.event_id=c.event_id AND e.source_hash=c.source_hash
        WHERE e.scope_key=? AND e.event_id=? AND e.state='settled' AND c.state='current'""",
                             (scope_key, event_id)).fetchone()
    if not row:
        raise _Refused("relationship_source_not_current")
    event = json.loads(row[1])
    if event.get("actor_id") != person_id:
        raise _Refused("relationship_person_mismatch")
    _validated_interaction(connection, scope_key, event, event.get("interaction"))
    return {"event_id": event_id, "source_hash": row[0], "candidate_revision": row[2]}


def _relationship_state(connection, scope_key, person_id):
    row = connection.execute("""SELECT meaning,evidence_json,updated_at FROM learning_entries
        WHERE scope_key=? AND kind='relationship' AND key=?""", (scope_key, person_id)).fetchone()
    if row is None:
        return {"revision": 0}
    evidence = json.loads(row[1])
    revision = evidence["revision"]
    try:
        source = _relationship_source(connection, scope_key, evidence["source"]["event_id"], person_id)
    except _Refused:
        return {"revision": revision, "state": "source_unavailable"}
    if source != evidence["source"]:
        return {"revision": revision, "state": "source_unavailable"}
    return {"revision": revision, "state": "tentative", "meaning": row[0], "reason": evidence["reason"],
            "source": source, "updated_at": row[2]}


def _apply_relationship_reflection(connection, scope_key, payload):
    fields = {"operation", "action_id", "entry_id", "meaning", "reason", "expected_revision", "speaker_id"}
    if set(payload) != fields:
        raise _Refused("invalid_input")
    action_id = _bounded(payload["action_id"], 100)
    person_id = _bounded(payload["speaker_id"], 160)
    event_id = _bounded(payload["entry_id"], 120)
    meaning = _bounded(payload["meaning"], 180)
    reason = _bounded(payload["reason"], 180)
    expected = payload["expected_revision"]
    if type(expected) is not int or not 0 <= expected < 2**53:
        raise _Refused("revision_invalid")
    payload_hash = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    replay = connection.execute("SELECT payload_hash,entry_id,event_json FROM learning_history WHERE scope_key=? AND action_id=?",
                                (scope_key, action_id)).fetchone()
    if replay:
        if replay[0] != payload_hash:
            raise _Refused("action_conflict")
        return {"status": "recorded", "entry_id": replay[1], "idempotent": True,
                "revision": json.loads(replay[2])["revision"]}
    current = _relationship_state(connection, scope_key, person_id)
    if current["revision"] != expected:
        raise _Refused("revision_conflict", current_revision=current["revision"])
    source = _relationship_source(connection, scope_key, event_id, person_id)
    entry_id = hashlib.sha256((scope_key + "\0relationship\0" + person_id).encode()).hexdigest()[:32]
    evidence = {"revision": expected + 1, "source": source, "reason": reason}
    now = _now()
    connection.execute("""INSERT INTO learning_entries VALUES(?,?,'relationship',?,?,'confirmed',?,?)
        ON CONFLICT(scope_key,entry_id) DO UPDATE SET meaning=excluded.meaning,evidence_json=excluded.evidence_json,
        updated_at=excluded.updated_at""", (scope_key, entry_id, person_id, meaning,
                                            json.dumps(evidence, ensure_ascii=False), now))
    audit = {**evidence, "operation": "reflect_relationship", "meaning": meaning, "previous": current}
    connection.execute("INSERT INTO learning_history VALUES(?,?,?,?,?,?)",
                       (scope_key, action_id, payload_hash, entry_id, json.dumps(audit, ensure_ascii=False), now))
    return {"status": "recorded", "entry_id": entry_id, "revision": expected + 1, "idempotent": False}


def _experience(connection: sqlite3.Connection, scope_key: str, operation: str, payload: dict[str, Any],
                *, owner_panel: bool = False) -> dict[str, Any]:
    if operation == "experience_index_backfill":
        return _load_experience_module("projection").backfill_experience_projection(connection,[scope_key],limit=16)
    if operation == "experience_revision_targets":
        event_id = _bounded(payload.get("event_id"),120)
        source_hash = _bounded(payload.get("source_hash"),128)
        row = connection.execute("SELECT source_hash,event_json,state FROM experience_events WHERE scope_key=? AND event_id=?",
                                 (scope_key,event_id)).fetchone()
        if not row or row[0]!=source_hash or row[2] not in {"queued","review","semantic_retry"}:
            raise _Refused("experience_source_mismatch")
        event = json.loads(row[1])
        module = _experience_query_module()
        attribution = module.experience_attribution(event)
        if attribution["statement_kind"] in {"reported","hypothetical"}:
            return {"status":"ok","candidates":[]}
        pool = module.load_experience_recall_pool(connection,[scope_key],event["facts"][:module.MAX_QUERY_CHARS],
                                                   actor_id=event["actor_id"])
        return {"status":"ok","candidates":[
            {"candidate_id":item["candidate_id"],"revision":item["revision"],"summary":item["summary"],
             "actor_id":item["actor_id"],"source_hash":item["source_refs"][0]["source_hash"]}
            for item in pool if item["attribution"].get("about_actor_id")==event["actor_id"]][:4]}
    if operation == "experience_enqueue":
        _only_fields(payload, _EXPERIENCE_EVENT_FIELDS | _EXPERIENCE_OPTIONAL_FIELDS)
        if not _EXPERIENCE_EVENT_FIELDS <= set(payload):
            raise _Refused("invalid_input")
        event = {"event_id": _bounded(payload["event_id"], 120), "source_hash": _bounded(payload["source_hash"], 128),
                 "occurred_at": _bounded(payload["occurred_at"], 100), "actor_id": _bounded(payload["actor_id"], 120),
                 "event_kind": _bounded(payload["event_kind"], 30), "facts": _bounded(payload["facts"], 1200, allow_empty=True),
                 "outcome": _bounded(payload["outcome"], 500, allow_empty=True)}
        if (event["event_kind"] not in {"chat", "tool_result", "exploration", "desktop"}
                and not (owner_panel and event["event_kind"] == "owner_correction")):
            raise _Refused("event_kind_invalid")
        if connection.execute("""SELECT 1 FROM experience_events WHERE scope_key=? AND state='forgotten'
                              AND (event_id=? OR source_hash=?) LIMIT 1""",
                              (scope_key, event["event_id"], event["source_hash"])).fetchone():
            raise _Refused("experience_forgotten")
        if "interaction" in payload:
            event["interaction"] = _validated_interaction(connection, scope_key, event, payload["interaction"])
        if "tool_method" in payload:
            event["tool_method"] = _validated_tool_method(event, payload["tool_method"])
        encoded = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        row = connection.execute("SELECT payload_hash FROM experience_events WHERE scope_key=? AND event_id=?", (scope_key, event["event_id"])).fetchone()
        if row:
            if row[0] != digest:
                legacy = json.dumps({field: event[field] for field in _EXPERIENCE_EVENT_FIELDS},
                                    ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                if not (_EXPERIENCE_OPTIONAL_FIELDS & event.keys()) or row[0] != hashlib.sha256(legacy.encode()).hexdigest():
                    raise _Refused("experience_conflict")
            return {"status": "queued", "event_id": event["event_id"], "idempotent": True}
        connection.execute("INSERT INTO experience_events VALUES(?,?,?,?,?,'queued',NULL,NULL,?,NULL)",
                           (scope_key,event["event_id"],event["source_hash"],digest,encoded,_now()))
        return {"status": "queued", "event_id": event["event_id"], "idempotent": False}
    if operation == "experience_pending":
        review = payload.get("include_review", False)
        if type(review) is not bool:
            raise _Refused("invalid_input")
        rows = connection.execute("""SELECT event_json FROM experience_events WHERE scope_key=?
            AND (state='queued' OR (? AND (state='review' OR
                 (state='semantic_retry' AND julianday(settled_at)<=julianday('now')))))
            ORDER BY CASE state WHEN 'queued' THEN 0 ELSE 1 END,created_at,event_id LIMIT 8""",
                                  (scope_key, review)).fetchall()
        retry_pending = review and connection.execute(
            "SELECT 1 FROM experience_events WHERE scope_key=? AND state='semantic_retry' LIMIT 1",(scope_key,)).fetchone()
        return {"status": "ok", "events": [json.loads(x[0]) for x in rows],
                **({"retry_pending":True} if retry_pending else {})}
    if operation == "experience_retry":
        event_id = _bounded(payload.get("event_id"),120)
        source_hash = _bounded(payload.get("source_hash"),128)
        reason = _bounded(payload.get("reason"),64)
        if not re.fullmatch(r"[a-z_]+",reason):
            raise _Refused("retry_reason_invalid")
        changed = connection.execute("""UPDATE experience_events SET state='semantic_retry',settle_hash=?,
             settled_at=strftime('%Y-%m-%dT%H:%M:%SZ','now','+3 minutes')
             WHERE scope_key=? AND event_id=? AND source_hash=? AND state IN ('queued','review','semantic_retry')""",
             (reason,scope_key,event_id,source_hash)).rowcount
        if not changed:
            raise _Refused("experience_source_mismatch")
        return {"status":"retry_scheduled","event_id":event_id}
    if operation in {"experience_defer","experience_observed_correction"}:
        event_id = _bounded(payload.get("event_id"), 120)
        source_hash = _bounded(payload.get("source_hash"), 128)
        row = connection.execute("SELECT source_hash,state FROM experience_events WHERE scope_key=? AND event_id=?",
                                 (scope_key,event_id)).fetchone()
        if not row or row[0] != source_hash:
            raise _Refused("experience_source_mismatch")
        defer_mode=payload.get("defer_mode","rules")
        if defer_mode not in {"rules","revision_ambiguous"}:
            raise _Refused("defer_mode_invalid")
        correction = _apply_observed_correction(connection,scope_key,event_id,source_hash) if defer_mode=="rules" else None
        if correction:
            if correction.get("status") == "corrected":
                return correction
            return _experience(connection,scope_key,"experience_settle",{"event_id":event_id,"source_hash":source_hash,
                "candidate":correction,"organizer_version":"rules-v1"})
        if operation == "experience_observed_correction":
            return {"status":"not_correction","event_id":event_id}
        state = "review" if defer_mode=="rules" else "revision_review"
        connection.execute("""UPDATE experience_events SET state=?,settle_hash=?
                              WHERE scope_key=? AND event_id=? AND state IN ('queued','review')""",
                              (state,"rules-v1" if state=="review" else "revision-ambiguous-v1",scope_key,event_id))
        connection.execute("""UPDATE experience_events SET state='review_expired',event_json='{}'
            WHERE scope_key=? AND state IN ('review','revision_review') AND
            (julianday(created_at)<julianday('now','-30 days') OR event_id IN (
                SELECT event_id FROM experience_events WHERE scope_key=? AND state IN ('review','revision_review')
                ORDER BY created_at DESC,event_id DESC LIMIT -1 OFFSET 128))""", (scope_key,scope_key))
        return {"status":"deferred","event_id":event_id}
    if operation == "experience_correct":
        fields = {"candidate_id", "expected_revision", "correction_event_id", "correction_source_hash", "replacement_summary"}
        _only_fields(payload, fields | {"evidence_quote"})
        if not fields <= set(payload):
            raise _Refused("invalid_input")
        candidate_id = _bounded(payload["candidate_id"], 100)
        revision = payload["expected_revision"]
        if type(revision) is not int or revision < 1:
            raise _Refused("revision_invalid")
        correction_event_id = _bounded(payload["correction_event_id"], 120)
        correction_source_hash = _bounded(payload["correction_source_hash"], 128)
        replacement_summary = _bounded(payload["replacement_summary"], 500)
        request_hash = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        correction = connection.execute(
            "SELECT source_hash,state,settle_hash,candidate_id,event_json FROM experience_events WHERE scope_key=? AND event_id=?",
            (scope_key, correction_event_id),
        ).fetchone()
        if correction is None:
            raise _Refused("experience_missing")
        if correction[0] != correction_source_hash:
            raise _Refused("experience_source_mismatch")
        if correction[1] == "settled":
            try:
                stored = json.loads(correction[4]).get("correction", {})
            except (TypeError, json.JSONDecodeError):
                stored = {}
            if correction[2] == request_hash and stored.get("request_hash") == request_hash:
                return {"status": "corrected", "event_id": correction_event_id,
                        "candidate_id": correction[3], "idempotent": True}
            raise _Refused("experience_conflict")
        if correction[1] not in {"queued", "review", "revision_review","semantic_retry"}:
            raise _Refused("experience_conflict")
        try:
            correction_event = json.loads(correction[4])
        except (TypeError, json.JSONDecodeError):
            raise _Refused("experience_invalid")
        quote = _bounded(payload["evidence_quote"],240) if "evidence_quote" in payload else None
        if quote is not None and quote not in correction_event.get("facts",""):
            raise _Refused("correction_evidence_invalid")
        old = connection.execute(
            "SELECT event_id,source_hash,summary,feeling,revision,state FROM experience_candidates WHERE scope_key=? AND candidate_id=?",
            (scope_key, candidate_id),
        ).fetchone()
        if old is None:
            raise _Refused("candidate_missing")
        if old[4] != revision:
            raise _Refused("revision_conflict", current_revision=old[4])
        if old[5] != "current":
            raise _Refused("candidate_superseded")
        original = connection.execute(
            "SELECT event_json,state,candidate_id FROM experience_events WHERE scope_key=? AND event_id=?",
            (scope_key, old[0]),
        ).fetchone()
        if original is None or original[1] != "settled" or original[2] != candidate_id:
            raise _Refused("candidate_not_current")
        try:
            original_event = json.loads(original[0])
        except (TypeError, json.JSONDecodeError):
            raise _Refused("experience_invalid")
        if correction_event.get("actor_id") != original_event.get("actor_id"):
            raise _Refused("correction_actor_mismatch")
        if quote is not None:
            attribution = _experience_query_module().experience_attribution(original_event)
            if attribution.get("about_actor_id")!=original_event.get("actor_id"):
                raise _Refused("correction_subject_unbound")
        new_id = hashlib.sha256((scope_key + "\0" + correction_event_id + "\0" + correction_source_hash).encode()).hexdigest()[:32]
        audit = {"operation": "experience_correct", "supersedes_candidate_id": candidate_id,
                 "supersedes_event_id": old[0], "supersedes_source_hash": old[1],
                 "previous_summary": old[2], "replacement_summary": replacement_summary,
                 "correction_event_id": correction_event_id, "correction_source_hash": correction_source_hash,
                 "actor_id": correction_event.get("actor_id"), "request_hash": request_hash,
                 **({"evidence_quote":quote} if quote else {})}
        connection.execute("UPDATE experience_candidates SET state='superseded' WHERE scope_key=? AND candidate_id=?",
                           (scope_key, candidate_id))
        connection.execute("UPDATE experience_events SET state='superseded' WHERE scope_key=? AND event_id=?",
                           (scope_key, old[0]))
        connection.execute("INSERT INTO experience_candidates(scope_key,candidate_id,event_id,source_hash,summary,feeling,revision,created_at,state,supersedes_candidate_id,audit_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           (scope_key, new_id, correction_event_id, correction_source_hash, replacement_summary,
                            old[3], revision + 1, _now(), "current", candidate_id,
                            json.dumps(audit, ensure_ascii=False, sort_keys=True, separators=(",", ":"))))
        updated_event = dict(correction_event)
        updated_event["organizer_version"] = "manual-v1"
        if correction_event.get("event_kind") == "owner_correction":
            updated_event["settlement_reason"] = "retained"
        updated_event["correction"] = audit
        settle_hash = request_hash
        connection.execute("UPDATE experience_events SET state='settled',settle_hash=?,candidate_id=?,settled_at=?,event_json=? WHERE scope_key=? AND event_id=?",
                           (settle_hash, new_id, _now(), json.dumps(updated_event, ensure_ascii=False, sort_keys=True, separators=(",", ":")), scope_key, correction_event_id))
        _load_experience_module("projection").project_candidate(connection,scope_key,new_id)
        return {"status": "corrected", "event_id": correction_event_id, "candidate_id": new_id,
                "supersedes_candidate_id": candidate_id, "revision": revision + 1, "idempotent": False}
    if operation == "experience_history":
        candidate_id = payload.get("candidate_id")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(experience_candidates)")}
        history_columns = {"state", "supersedes_candidate_id", "audit_json"} <= columns
        state_expr = "state,supersedes_candidate_id,audit_json" if history_columns else "'current',NULL,'{}'"
        if candidate_id is not None:
            candidate_id = _bounded(candidate_id, 100)
            parent_column = "supersedes_candidate_id" if history_columns else "NULL"
            seed = connection.execute(f"SELECT {parent_column},candidate_id FROM experience_candidates WHERE scope_key=? AND candidate_id=?",
                                      (scope_key, candidate_id)).fetchone()
            if seed is None:
                raise _Refused("candidate_missing")
            root = seed[0] or seed[1]
            for _ in range(32):
                parent = connection.execute(f"SELECT {parent_column} FROM experience_candidates WHERE scope_key=? AND candidate_id=?",
                                            (scope_key, root)).fetchone()
                if parent is None or parent[0] is None:
                    break
                root = parent[0]
            else:
                raise _Refused("experience_history_limit")
            if history_columns:
                rows = connection.execute("""WITH RECURSIVE chain(candidate_id) AS (
                    SELECT ? UNION SELECT c.candidate_id FROM experience_candidates AS c
                    JOIN chain AS p ON c.supersedes_candidate_id=p.candidate_id WHERE c.scope_key=?)
                    SELECT candidate_id,event_id,source_hash,summary,feeling,revision,state,supersedes_candidate_id,audit_json,created_at
                    FROM experience_candidates WHERE scope_key=? AND candidate_id IN (SELECT candidate_id FROM chain)
                    AND state!='forgotten'
                    ORDER BY revision,event_id LIMIT 32""", (root, scope_key, scope_key)).fetchall()
            else:
                rows = connection.execute("SELECT candidate_id,event_id,source_hash,summary,feeling,revision,'current',NULL,'{}',created_at FROM experience_candidates WHERE scope_key=? AND candidate_id=?", (scope_key, candidate_id)).fetchall()
        else:
            visible_state = "AND state!='forgotten'" if history_columns else ""
            rows = connection.execute(f"SELECT candidate_id,event_id,source_hash,summary,feeling,revision,{state_expr},created_at FROM experience_candidates WHERE scope_key=? {visible_state} ORDER BY created_at DESC,event_id LIMIT 50", (scope_key,)).fetchall()
        return {"status": "ok", "history": [{"candidate_id": r[0], "event_id": r[1], "source_hash": r[2],
                "summary": r[3], "feeling": r[4], "revision": r[5], "state": r[6],
                "supersedes_candidate_id": r[7], "audit": json.loads(r[8]), "created_at": r[9]}
                for r in rows if r[6] != "forgotten"]}
    _only_fields(payload, {"event_id", "source_hash", "candidate", "organizer_version", "settlement_reason"})
    if not {"event_id", "source_hash", "candidate"} <= set(payload): raise _Refused("invalid_input")
    version = payload.get("organizer_version", "manual-v1")
    if version not in {"manual-v1", "rules-v1", "semantic-v1"}:
        raise _Refused("organizer_version_invalid")
    event_id, source_hash = _bounded(payload["event_id"],120), _bounded(payload["source_hash"],128)
    candidate = payload["candidate"]
    settlement_reason = payload.get("settlement_reason")
    if "settlement_reason" in payload and (candidate is not None or settlement_reason not in
            {"no_durable_value", "unreadable_material", "unclear_attribution"}):
        raise _Refused("settlement_reason_invalid")
    if candidate is not None:
        if not isinstance(candidate,dict) or set(candidate)-{"summary","feeling","retrieval_cues","retention"} or "summary" not in candidate: raise _Refused("candidate_invalid")
        cues = candidate.get("retrieval_cues", [])
        if not isinstance(cues, list) or len(cues) > 6 or any(not isinstance(cue, str) or not cue.strip() or len(cue) > 48 for cue in cues):
            raise _Refused("retrieval_cues_invalid")
        candidate = {"summary":_bounded(candidate["summary"],500), "feeling":_bounded(candidate.get("feeling",""),100,required=False,allow_empty=True)}
        if "retrieval_cues" in payload["candidate"]:
            candidate["retrieval_cues"] = [cue.strip() for cue in cues]
        retention = payload["candidate"].get("retention")
        if retention is not None:
            if (version != "semantic-v1" or not isinstance(retention, dict)
                    or set(retention) != {"kind", "evidence_quote"}
                    or retention["kind"] not in {"explicit_agreement", "self_identity"}):
                raise _Refused("candidate_retention_invalid")
            candidate["retention"] = {"kind": retention["kind"], "evidence_quote": _bounded(retention["evidence_quote"], 160)}
    encoded = json.dumps({"settlement_reason": settlement_reason} if settlement_reason else candidate,
                         ensure_ascii=False,sort_keys=True,separators=(",",":"))
    settle_hash = hashlib.sha256((source_hash+"\0"+encoded).encode()).hexdigest()
    row = connection.execute("SELECT source_hash,state,settle_hash,candidate_id FROM experience_events WHERE scope_key=? AND event_id=?",(scope_key,event_id)).fetchone()
    if not row: raise _Refused("experience_missing")
    if row[0] != source_hash: raise _Refused("experience_source_mismatch")
    if row[1] == "forgotten": raise _Refused("experience_forgotten")
    if row[1] == "review_expired": raise _Refused("experience_review_expired")
    if row[1] == "settled":
        if row[2] != settle_hash: raise _Refused("experience_conflict")
        return {"status":"settled","event_id":event_id,"candidate_id":row[3],"idempotent":True}
    if row[1] not in {"queued", "review", "semantic_retry"}: raise _Refused("experience_superseded")
    candidate_id = hashlib.sha256((scope_key+"\0"+event_id+"\0"+source_hash).encode()).hexdigest()[:32] if candidate is not None else None
    if candidate is not None:
        connection.execute("INSERT INTO experience_candidates(scope_key,candidate_id,event_id,source_hash,summary,feeling,revision,created_at,state,supersedes_candidate_id,audit_json) VALUES(?,?,?,?,?,?,1,?,'current',NULL,'{}')",(scope_key,candidate_id,event_id,source_hash,candidate["summary"],candidate["feeling"],_now()))
    event_row = connection.execute("SELECT event_json FROM experience_events WHERE scope_key=? AND event_id=?",(scope_key,event_id)).fetchone()
    source_event = json.loads(event_row[0])
    event_json = source_event if candidate is not None else {
        key: source_event[key] for key in ("event_id", "source_hash", "occurred_at", "event_kind", "outcome")
        if key in source_event}
    event_json["settlement_reason"] = ("retained" if candidate is not None
                                       else settlement_reason or "not_retained_unspecified")
    event_json["organizer_version"] = version
    if candidate is not None and (retention := _experience_query_module().source_retention_kind(source_event, candidate.get("retention"))):
        event_json["retention_kind"] = retention
    if candidate is not None and "retrieval_cues" in candidate:
        event_json["retrieval_cues"] = candidate["retrieval_cues"]
    connection.execute("UPDATE experience_events SET state='settled',settle_hash=?,candidate_id=?,settled_at=?,event_json=? WHERE scope_key=? AND event_id=?",
                       (settle_hash,candidate_id,_now(),json.dumps(event_json,ensure_ascii=False,sort_keys=True,separators=(",",":")),scope_key,event_id))
    if candidate_id is not None:
        _load_experience_module("projection").project_candidate(connection,scope_key,candidate_id)
    return {"status":"settled","event_id":event_id,"candidate_id":candidate_id,"idempotent":False}


def archive_desktop_experience(connection: sqlite3.Connection, *, owner_session: str, conversation_id: str,
                               turn_id: str, source_hash: str, occurred_at: str, user_text: str) -> dict[str, Any]:
    """Stage and settle a verified completed owner turn in the hook's existing transaction."""
    scope_key, scope_json = _normalize_scope({"personaId": "wakaba_mutsumi", "sessionId": owner_session,
                                             "kind": "desktop", "conversationId": conversation_id, "botId": "nai"})
    _schema(connection, include_experience=True)
    _ensure_scope(connection, scope_key, scope_json)
    event_id = f"desktop:{turn_id}"
    text = user_text.strip()
    _experience(connection, scope_key, "experience_enqueue", {"event_id": event_id, "source_hash": source_hash,
        "occurred_at": occurred_at, "actor_id": "owner", "event_kind": "desktop", "facts": text, "outcome": "completed"})
    significant = re.search(r"我(?:一直|第一次|终于|最喜欢|很喜欢|很讨厌|以后想|更喜欢|希望以后|决定)|我们.{0,18}(?:一起|第一次|说好|约好)", text)
    if not significant:
        return _experience(connection, scope_key, "experience_defer", {"event_id": event_id, "source_hash": source_hash})
    candidate = {"summary": f"对方说：「{text[:300]}」"}
    return _experience(connection, scope_key, "experience_settle",
                       {"event_id": event_id, "source_hash": source_hash, "candidate": candidate, "organizer_version":"rules-v1"})


def _apply_action(connection: sqlite3.Connection, scope_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    action_id = _bounded(payload.get("action_id"), 100)
    action = _bounded(payload.get("operation"), 20)
    if action not in {"propose", "confirm", "correct", "reject", "recall"}:
        raise _Refused("action_invalid")
    _only_fields(payload, {"action_id", "operation", "kind", "key", "meaning", "entry_id", "source_ids", "reason", "query"})
    normalized = {key: value for key, value in payload.items() if key != "action_id"}
    payload_hash = hashlib.sha256(json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    prior = connection.execute("SELECT payload_hash,entry_id FROM learning_history WHERE scope_key=? AND action_id=?", (scope_key, action_id)).fetchone()
    if prior:
        if prior[0] != payload_hash:
            raise _Refused("action_conflict")
        return {"status": "recorded", "action_id": action_id, "entry_id": prior[1], "idempotent": True}
    if action == "recall":
        query = _bounded(payload.get("query", ""), 300, required=False)
        experiences = _search_experiences(connection, [scope_key], query)
        return {"status": "ok", "entries": _read_entries(connection, scope_key, query),
                **({"experiences":experiences} if experiences else {})}

    reason = _bounded(payload.get("reason"), 300)
    source_ids = payload.get("source_ids", [])
    entry_id = payload.get("entry_id")
    event: dict[str, Any] = {"operation": action, "reason": reason, "source_ids": source_ids}
    if action == "propose":
        kind = _bounded(payload.get("kind"), 20)
        if kind not in {"slang", "fact"}:
            raise _Refused("kind_invalid")
        key = _bounded(payload.get("key"), 50)
        meaning = _bounded(payload.get("meaning"), 300)
        evidence = _evidence(connection, scope_key, source_ids, key if kind == "slang" else "")
        existing = connection.execute(
            "SELECT entry_id,meaning,state,evidence_json FROM learning_entries WHERE scope_key=? AND kind=? AND key=? AND state IN ('candidate','confirmed') ORDER BY updated_at DESC LIMIT 1",
            (scope_key, kind, key),
        ).fetchone()
        if existing:
            entry_id, old_meaning, state, old_json = existing
            if old_meaning != meaning:
                raise _Refused("entry_exists", entry_id=entry_id)
            old_evidence = json.loads(old_json)
            merged = old_evidence + [item for item in evidence if item["source_id"] not in {x["source_id"] for x in old_evidence}]
            if len(merged) > MAX_EVIDENCE:
                raise _Refused("evidence_capacity")
            connection.execute("UPDATE learning_entries SET evidence_json=?,updated_at=? WHERE scope_key=? AND entry_id=?",
                               (json.dumps(merged, ensure_ascii=False), _now(), scope_key, entry_id))
            event.update({"kind": kind, "key": key, "meaning": meaning, "evidence": evidence,
                          "new_state": state, "reused_entry": True})
            connection.execute("INSERT INTO learning_history VALUES(?,?,?,?,?,?)",
                               (scope_key, action_id, payload_hash, entry_id, json.dumps(event, ensure_ascii=False, sort_keys=True), _now()))
            return {"status": "recorded", "action_id": action_id, "entry_id": entry_id, "idempotent": False}
        count = connection.execute("SELECT COUNT(*) FROM learning_entries").fetchone()[0]
        if count >= MAX_ENTRIES:
            raise _Refused("entry_capacity")
        entry_id = hashlib.sha256((scope_key + "\0" + action_id).encode("utf-8")).hexdigest()[:32]
        connection.execute("INSERT INTO learning_entries VALUES(?,?,?,?,?,?,?,?)",
                           (scope_key, entry_id, kind, key, meaning, "candidate", json.dumps(evidence, ensure_ascii=False), _now()))
        event.update({"kind": kind, "key": key, "meaning": meaning, "evidence": evidence, "new_state": "candidate"})
    else:
        entry_id = _bounded(entry_id, 100)
        row = connection.execute("SELECT kind,key,meaning,state,evidence_json FROM learning_entries WHERE scope_key=? AND entry_id=? AND kind IN ('slang','fact')", (scope_key, entry_id)).fetchone()
        if row is None:
            raise _Refused("entry_missing")
        if row[3] == "rejected":
            raise _Refused("entry_rejected")
        if row[3] == "forgotten":
            raise _Refused("experience_forgotten")
        if action in {"confirm", "correct"}:
            evidence = _evidence(connection, scope_key, source_ids, row[1] if row[0] == "slang" else "")
            old_evidence = json.loads(row[4])
            merged = old_evidence + [item for item in evidence if item["source_id"] not in {x["source_id"] for x in old_evidence}]
            if len(merged) > MAX_EVIDENCE:
                raise _Refused("evidence_capacity")
            meaning = _bounded(payload.get("meaning"), 300) if action == "correct" else row[2]
            new_state = "confirmed"
            connection.execute("UPDATE learning_entries SET meaning=?,state=?,evidence_json=?,updated_at=? WHERE scope_key=? AND entry_id=?",
                               (meaning, new_state, json.dumps(merged, ensure_ascii=False), _now(), scope_key, entry_id))
            event.update({"old_meaning": row[2], "meaning": meaning, "new_state": new_state, "evidence": evidence})
        else:
            connection.execute("UPDATE learning_entries SET state='rejected',updated_at=? WHERE scope_key=? AND entry_id=?", (_now(), scope_key, entry_id))
            event.update({"meaning": row[2], "new_state": "rejected"})
    connection.execute("INSERT INTO learning_history VALUES(?,?,?,?,?,?)",
                       (scope_key, action_id, payload_hash, entry_id, json.dumps(event, ensure_ascii=False, sort_keys=True), _now()))
    return {"status": "recorded", "action_id": action_id, "entry_id": entry_id, "idempotent": False}


def _record_expression_feedback(conn, scope_key, source_id, digest, sender, text, observed_at):
    from companion_style_feedback import _style_category

    category = _style_category(text)
    if not category:
        return
    entry_id = hashlib.sha256(f"{scope_key}\0expression\0{sender}\0{category}".encode()).hexdigest()[:32]
    prior = conn.execute("SELECT evidence_json,updated_at FROM learning_entries WHERE scope_key=? AND entry_id=?",
                         (scope_key, entry_id)).fetchone()
    if prior and prior[1] >= observed_at:
        return
    evidence = {"source_id": source_id, "source_hash": digest, "category": category,
                "revision": json.loads(prior[0])["revision"] + 1 if prior else 1}
    conn.execute("""INSERT INTO learning_entries VALUES(?,?,'expression',?,?,'confirmed',?,?)
        ON CONFLICT(scope_key,entry_id) DO UPDATE SET meaning=excluded.meaning,
            evidence_json=excluded.evidence_json,updated_at=excluded.updated_at""",
        (scope_key, entry_id, sender, text, json.dumps(evidence, ensure_ascii=False), observed_at))
    conn.execute("""DELETE FROM learning_entries WHERE scope_key=? AND entry_id IN (
        SELECT entry_id FROM learning_entries WHERE scope_key=? AND kind='expression'
        ORDER BY updated_at DESC,entry_id DESC LIMIT -1 OFFSET 24)""", (scope_key, scope_key))


def _read_expression_feedback(conn, scope_key, speaker):
    if not speaker:
        return []
    rows = conn.execute("""SELECT meaning,evidence_json FROM learning_entries
        WHERE scope_key=? AND kind='expression' AND key=? AND state='confirmed'
        ORDER BY updated_at DESC,entry_id DESC LIMIT 2""", (scope_key, speaker)).fetchall()
    result = []
    for text, raw in rows:
        evidence = json.loads(raw)
        if not _forgotten_digest(conn, scope_key, evidence["source_hash"]):
            result.append({"text": text, "speaker_id": speaker, **evidence})
    return result


def dispatch(root: Path, scope: dict, operation: str, payload: dict) -> dict:
    """Perform a bounded, scope-isolated observation, action, or read."""
    try:
        if not isinstance(payload, dict):
            raise _Refused("invalid_input")
        scope_key, scope_json = _normalize_scope(scope)
        if operation not in {"observe", "context", "action", "status", "experience_enqueue", "experience_pending", "experience_settle", "experience_defer", "experience_observed_correction", "experience_correct", "experience_history", "experience_index_backfill", "experience_revision_targets","experience_retry"}:
            raise _Refused("operation_invalid")
        if scope["kind"] == "desktop" and operation not in {"experience_enqueue","experience_pending","experience_settle","experience_defer","experience_observed_correction","experience_correct","experience_history","experience_index_backfill","experience_revision_targets","experience_retry","status"}:
            raise _Refused("operation_invalid")
        catalog = _catalog()
        database = catalog._database_path(Path(root), create=False)
        if database.is_symlink():
            raise _Refused("catalog_path_unavailable")
        if operation == "experience_index_backfill":
            if payload:
                raise _Refused("invalid_input")
            has_candidates = False
            if database.is_file():
                probe = catalog._connect_readonly(database)
                try:
                    has_candidates = bool(probe.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='experience_candidates'").fetchone())
                finally:
                    probe.close()
            if not has_candidates:
                return {"status":"ok","processed":0,"ready":0,"missing_cues":0,"stale":0}
        _only_fields(payload, {"source_id", "digest", "sender_id", "text", "time", "direct_expression_feedback"} if operation == "observe" else {"action_id", "operation", "kind", "key", "meaning", "entry_id", "source_ids", "reason", "query", "expected_revision", "speaker_id"} if operation == "action" else {"query","speaker_id","tool_capability"} if operation == "context" else _EXPERIENCE_EVENT_FIELDS | _EXPERIENCE_OPTIONAL_FIELDS if operation == "experience_enqueue" else {"event_id", "source_hash", "candidate", "organizer_version", "settlement_reason"} if operation == "experience_settle" else {"event_id", "source_hash","defer_mode"} if operation == "experience_defer" else {"event_id", "source_hash","reason"} if operation == "experience_retry" else {"event_id", "source_hash"} if operation in {"experience_observed_correction","experience_revision_targets"} else {"include_review"} if operation == "experience_pending" else {"candidate_id"} if operation == "experience_history" else {"candidate_id", "expected_revision", "correction_event_id", "correction_source_hash", "replacement_summary","evidence_quote"} if operation == "experience_correct" else set())
        if operation in {"context", "status", "experience_pending", "experience_history","experience_revision_targets"} and not database.is_file():
            if operation == "experience_pending":
                return {"status": "ok", "events": []}
            if operation == "experience_history":
                return {"status": "ok", "history": []}
            return {"status": "empty", "observations": [], "entries": [], "counts": {}, "error_count": 0}
        if operation in {"context", "status", "experience_pending", "experience_history","experience_revision_targets"}:
            conn = catalog._connect_readonly(database)
            readonly = True
        else:
            database = catalog._database_path(Path(root), create=True)
            if database.is_symlink():
                raise _Refused("catalog_path_unavailable")
            conn = catalog._connect_readwrite(database)
            readonly = False
        try:
            if not readonly:
                conn.execute("BEGIN IMMEDIATE")
                _schema(conn, operation.startswith("experience_"))
            if readonly:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"learning_scopes", "learning_observations", "learning_entries", "learning_history"} <= tables:
                    if operation == "experience_pending":
                        return {"status": "ok", "events": []}
                    if operation == "experience_history":
                        return {"status": "ok", "history": []}
                    return {"status": "empty", "observations": [], "entries": [], "counts": {}, "error_count": 0}
                _validate_catalog_scope(conn, scope_json)
                registered = conn.execute("SELECT scope_json FROM learning_scopes WHERE scope_key=?", (scope_key,)).fetchone()
                if registered is None:
                    if operation == "experience_pending":
                        return {"status": "ok", "events": []}
                    if operation == "experience_history":
                        return {"status": "ok", "history": []}
                    return {"status": "empty", "observations": [], "entries": [], "counts": {}, "error_count": 0}
                if registered[0] != scope_json:
                    raise _Refused("scope_mismatch")
            else:
                _ensure_scope(conn, scope_key, scope_json)
            if operation == "observe":
                source_id = _bounded(payload.get("source_id"), 200)
                digest = _bounded(payload.get("digest"), 128)
                sender_id = _bounded(payload.get("sender_id"), 200)
                text = _bounded(payload.get("text"), 1200, required=False, allow_empty=True)
                if _forgotten_digest(conn, scope_key, digest):
                    raise _Refused("experience_forgotten")
                observed_at = _bounded(payload.get("time", _now()), 100)
                current = conn.execute("SELECT digest FROM learning_observations WHERE scope_key=? AND source_id=?", (scope_key, source_id)).fetchone()
                if current:
                    if current[0] != digest:
                        raise _Refused("observation_conflict")
                    result = {"status": "recorded", "idempotent": True}
                else:
                    count = conn.execute("SELECT COUNT(*) FROM learning_observations WHERE scope_key=?", (scope_key,)).fetchone()[0]
                    if count >= MAX_OBSERVATIONS:
                        conn.execute("DELETE FROM learning_observations WHERE scope_key=? AND source_id=(SELECT source_id FROM learning_observations WHERE scope_key=? ORDER BY rowid ASC LIMIT 1)", (scope_key, scope_key))
                    conn.execute("INSERT INTO learning_observations VALUES(?,?,?,?,?,?)", (scope_key, source_id, digest, sender_id, text, observed_at))
                    if scope["kind"] == "group" and payload.get("direct_expression_feedback") is True:
                        _record_expression_feedback(conn, scope_key, source_id, digest, sender_id, text, observed_at)
                    result = {"status": "recorded", "idempotent": False}
            elif operation == "action":
                result = (_apply_relationship_reflection(conn, scope_key, payload)
                          if payload.get("operation") == "reflect_relationship" else _apply_action(conn, scope_key, payload))
            elif operation == "context":
                if "tool_capability" in payload:
                    return {"status": "ok", "tool_methods": _read_tool_methods(conn, scope_key, payload["tool_capability"])}
                query = _bounded(payload.get("query", ""), 300, required=False)
                speaker = _bounded(payload["speaker_id"],160) if "speaker_id" in payload else None
                visible = """AND NOT EXISTS(SELECT 1 FROM experience_events e
                    WHERE e.scope_key=o.scope_key AND e.source_hash=o.digest AND e.state='forgotten')""" if _has_experience_events(conn) else ""
                observations = conn.execute(f"""SELECT o.source_id,o.sender_id,o.text FROM learning_observations o
                    WHERE o.scope_key=? {visible} ORDER BY o.rowid DESC LIMIT 8""", (scope_key,)).fetchall()
                selected = [{"source_id": row[0], "sender_id": row[1], "text": row[2][:240]} for row in observations]
                result = {"status": "ok", "observations": selected, "entries": _read_entries(conn, scope_key, query)}
                experiences = _search_experiences(conn, [scope_key], query, {scope_key:speaker} if speaker else None)
                if experiences:
                    result["experiences"] = experiences
                interactions = _read_relationship_context(conn, scope_key, speaker, query)
                if interactions:
                    result["relationship_context"] = interactions
                expression = _read_expression_feedback(conn, scope_key, speaker)
                if expression:
                    result["expression_feedback"] = expression
                health = _experience_query_module().experience_projection_health(conn,[scope_key])
                if health["current"]:
                    result["experience_index"] = health
            elif operation.startswith("experience_"):
                result = _experience(conn, scope_key, operation, payload)
            else:
                result = _status(conn, scope_key)
            if not readonly:
                conn.execute("COMMIT")
            return result
        except Exception:
            if not readonly and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
    except _Refused as exc:
        return {"status": "refused", "code": exc.code, **exc.details}
    except Exception:
        # Safe finite error surface: never expose a filesystem path or SQLite detail.
        return {"status": "refused", "code": "storage_unavailable"}


def main() -> int:
    try:
        request = json.load(sys.stdin)
        result = dispatch(Path(request["root"]), request["scope"], request["operation"], request.get("payload", {}))
    except Exception:
        result = {"status": "refused", "code": "invalid_request"}
    sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
