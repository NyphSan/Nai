"""Scope-bound learning agenda references stored in the canonical memory catalog.

The agenda contains pointers and execution state only. It never copies chat
messages or creates a second memory database. Callers still use the existing
daily reader/reflection pipeline for the bounded work itself.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
from uuid import UUID, uuid4
from companion_errors import SAFE_FAILURE_CATEGORIES, SAFE_FAILURE_PHASES


TABLE = "companion_learning_agenda"
MAX_ITEMS = 100
MAX_SEEDS = 12
MAX_QUESTION = 300
MAX_QUOTE = 600
QUESTION_FOLLOW_RELEASED = True
QUESTION_SOURCE_LEADS_RELEASED = True
QUESTION_ENTITY_SEARCH_RELEASED = True
LEASE_SECONDS_MAX = 3600
_DISCOVERY_VERSION = "link-discovery-v2"
_PUBLIC_TOPIC_INDEX = {
    # Fixed official-host endpoints. Never accept a host or path from stored data.
    "science_nasa": ("science.nasa.gov", "/universe/"),
    "technology_iana": ("www.iana.org", "/assignments/"),
    "encyclopedia_stanford": ("plato.stanford.edu", "/contents.html"),
}
_URL = re.compile(r"https://[^\s<>\"'`]+", re.IGNORECASE)
_TRAILING_URL_PUNCTUATION = "，。；：！？、）》】」』>,.)]}'\""
_TERMINAL = {"learned", "no_learning", "source_unreadable", "updated", "no_work", "stale", "retired", "exhausted"}
_STATUSES = _TERMINAL | {"ready", "claimed", "running", "failed", "retryable"}
_INTERRUPT_REASONS = {"wake_learning_timeout", "wake_learning_child_failed", "wake_learning_result_invalid",
                      "child_failed", "result_invalid", "result_unverified", "finish_failed",
                      "child_exited_without_result"}


class AgendaError(ValueError):
    pass


def _load_module(name: str) -> Any:
    path = Path(__file__).with_name(f"companion_{name}.py")
    spec = importlib.util.spec_from_file_location(f"_learning_agenda_{name}", path)
    if spec is None or spec.loader is None:
        raise AgendaError("runtime_module_unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _runtime() -> tuple[Any, Any, Any]:
    return _load_module("memory_catalog"), _load_module("learning"), _load_module("growth_store")


def _now(value: str | datetime | None = None) -> datetime:
    if value is None:
        result = datetime.now(timezone.utc)
    elif isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise AgendaError("timestamp_invalid") from exc
    else:
        raise AgendaError("timestamp_invalid")
    if result.tzinfo is None:
        raise AgendaError("timestamp_invalid")
    return result.astimezone(timezone.utc)


def _stamp(value: str | datetime | None = None) -> str:
    return _now(value).isoformat(timespec="seconds").replace("+00:00", "Z")


def _safe_trigger_id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", value) is not None


def _scope(scope: dict[str, Any], growth: Any) -> tuple[str, str]:
    if not isinstance(scope, dict) or scope.get("kind") not in {"private", "group"}:
        raise AgendaError("bound_chat_scope_required")
    try:
        return growth.normalize_scope(scope)
    except Exception as exc:
        raise AgendaError("scope_invalid") from exc


def _open(root: str | Path, scope: dict[str, Any], *, write: bool,
          create_table: bool = False) -> tuple[sqlite3.Connection, str, str, Any, Any, Any]:
    catalog, learning, growth = _runtime()
    root_path = Path(root).resolve(strict=True)
    scope_key, scope_json = _scope(scope, growth)
    path = catalog._database_path(root_path, create=False)
    if path.is_symlink() or not path.is_file():
        raise AgendaError("catalog_unavailable")
    if write:
        conn = sqlite3.connect(path, timeout=10.0, isolation_level=None)
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
    else:
        conn = catalog._connect_readonly(path)
    try:
        learning._validate_catalog_scope(conn, scope_json)
        registered = conn.execute("SELECT scope_json FROM learning_scopes WHERE scope_key=?", (scope_key,)).fetchone()
        if registered is None or registered[0] != scope_json:
            raise AgendaError("scope_mismatch")
        table_exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone()
        if create_table or (write and table_exists):
            _ensure_schema(conn)
    except Exception:
        conn.close()
        raise
    return conn, scope_key, scope_json, catalog, learning, growth


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE}(
        scope_key TEXT NOT NULL,
        agenda_id TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        action_kind TEXT NOT NULL DEFAULT 'public_read',
        source_id TEXT NOT NULL,
        source_hash TEXT NOT NULL,
        source_revision INTEGER NOT NULL,
        candidate_id TEXT,
        revision INTEGER,
        question TEXT NOT NULL,
        url TEXT NOT NULL,
        seed_source TEXT NOT NULL,
        status TEXT NOT NULL,
        claim_token TEXT,
        last_claim_token TEXT,
        lease_until TEXT,
        started_at TEXT,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        result_json TEXT,
        result_hash TEXT,
        last_trigger_id TEXT,
        question_id TEXT,
        question_revision INTEGER,
        last_progress_at TEXT,
        attempt_history_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(scope_key,agenda_id),
        UNIQUE(scope_key,seed_source)
    )""")
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({TABLE})")}
    if "started_at" not in columns:
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN started_at TEXT")
    if "action_kind" not in columns:
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN action_kind TEXT NOT NULL DEFAULT 'public_read'")
    if "last_trigger_id" not in columns:
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN last_trigger_id TEXT")
    if "question_id" not in columns:
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN question_id TEXT")
    if "question_revision" not in columns:
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN question_revision INTEGER")
    if "last_progress_at" not in columns:
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN last_progress_at TEXT")
    if "attempt_history_json" not in columns:
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN attempt_history_json TEXT")


def _https_url(value: str) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 180:
        return None
    parsed = urlsplit(value)
    if (parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.fragment):
        return None
    return value


def validate_public_topic(topic: Any, topic_kind: Any) -> tuple[str, str] | None:
    """Validate a short abstract public topic without accepting source prose.

    Callers must supply this field from local reflection. This helper only
    checks its shape and explicit personal-data patterns; it never derives a
    topic from a question, rationale, or source event.
    """
    if (not isinstance(topic, str) or not isinstance(topic_kind, str)
            or topic_kind not in _PUBLIC_TOPIC_INDEX):
        return None
    value = " ".join(topic.split())
    if (not value or len(value) > 80 or len(value) < 3
            or re.search(r"https?://|www\.|@|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", value, re.IGNORECASE)
            or re.search(r"\d{7,}", value)
            or any(ord(char) < 32 for char in value)):
        return None
    return topic_kind, value


def public_topic_search_url(topic: Any, topic_kind: Any) -> str | None:
    """Return a fixed official index URL; topic text never leaves local selection."""
    checked = validate_public_topic(topic, topic_kind)
    if checked is None:
        return None
    kind, _value = checked
    host, path = _PUBLIC_TOPIC_INDEX[kind]
    return f"https://{host}{path}"


def public_topic_link_terms(topic: Any, topic_kind: Any) -> tuple[str, ...]:
    """Return local-only directory matching terms; never use them in a request."""
    checked = validate_public_topic(topic, topic_kind)
    if checked is None:
        return ()
    kind, value = checked
    if kind == "encyclopedia_stanford":
        terms = re.findall(r"[a-z]{3,}", value.casefold())
        stop = {"about", "after", "from", "into", "that", "their", "there", "this", "with", "what", "when", "where", "which"}
        return tuple(dict.fromkeys(term for term in terms if term not in stop))[:8]
    return (value.casefold(),)


def _own_question_index(root: str | Path, scope: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], str]:
    """Read only the registered KEEP questions for this exact scope."""
    try:
        store = _load_module("own_questions")
        response = store.list_questions(root, scope, limit=MAX_ITEMS)
    except Exception:
        return {}, "unavailable"
    if not isinstance(response, dict) or response.get("status") not in {"ok", "ready", "empty"}:
        return {}, str(response.get("status"))[:80] if isinstance(response, dict) else "invalid"
    items = response.get("items", response.get("questions", []))
    if not isinstance(items, list):
        return {}, "invalid"
    output: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        question_id = item.get("question_id")
        if (not isinstance(question_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", question_id)
                or type(item.get("revision")) is not int or item["revision"] < 1
                or item.get("state") not in {"open", "partial", "answered", "put_aside"}):
            continue
        output[question_id] = item
    return output, "ok"


def _question_material(item: dict[str, Any]) -> dict[str, str] | None:
    materials = item.get("materials")
    if not isinstance(materials, list):
        return None
    for material in reversed(materials):
        if not isinstance(material, dict):
            continue
        # Agenda reads are progress history, not fresh discovery seeds. Their
        # verified follow-up links are already represented by child agenda rows.
        if material.get("agenda_id") is not None:
            continue
        url = _https_url(material.get("url"))
        digest = material.get("sha256", material.get("sha", material.get("source_sha256")))
        if url and isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest):
            return {"url": url, "sha256": digest}
    return None


def _completed_question_read_urls(root: str | Path, scope: dict[str, Any],
                                  question_id: str, question_revision: int) -> set[str]:
    """Return URLs actually read by this exact question revision and scope."""
    conn, scope_key, _scope_json, _catalog, _learning, _growth = _open(root, scope, write=False)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
            return set()
        rows = conn.execute(f"""SELECT url,status,action_kind,started_at,attempt_count,
            result_json,result_hash,question_id,question_revision FROM {TABLE}
            WHERE scope_key=? AND question_id=? AND question_revision=?""",
            (scope_key, question_id, question_revision)).fetchall()
        output = set()
        for url, status, action_kind, started_at, attempts, result_json, result_hash, qid, revision in rows:
            result = _decode_result(result_json, result_hash)
            if (status not in {"learned", "no_learning"} or action_kind != "public_read"
                    or not isinstance(started_at, str) or not started_at
                    or type(attempts) is not int or attempts < 1 or qid != question_id
                    or revision != question_revision or not _https_url(url)
                    or not isinstance(result, dict) or result.get("status") != status
                    or result.get("question_id") != question_id
                    or result.get("question_revision") != question_revision
                    or result.get("source") != url
                    or not isinstance(result.get("source_sha256"), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", result["source_sha256"])):
                continue
            output.add(url)
        return output
    finally:
        conn.close()


def _question_item_current(question_index: dict[str, dict[str, Any]], item: dict[str, Any], *,
                           root: str | Path | None = None,
                           scope: dict[str, Any] | None = None) -> bool:
    question_id = item.get("question_id")
    current = question_index.get(question_id) if isinstance(question_id, str) else None
    if (not current or current.get("state") not in {"open", "partial"}
            or current.get("revision") != item.get("question_revision")):
        return False
    source_kind = item.get("source_kind")
    if source_kind == "own_question_lead":
        if current.get("question") != item.get("question"):
            return False
        match = re.fullmatch(r"ownq-lead:([a-f0-9]{32}):(\d+):(question-lead-[a-f0-9]{32})",
                             item.get("source_id") or "")
        if (not match or match.group(1) != question_id
                or match.group(2) != str(item.get("question_revision"))
                or item.get("action_kind") != "public_read" or not _https_url(item.get("url"))):
            return False
        if root is None or scope is None:
            return False
        resolved = _load_module("question_sources").resolve_question_leads(root, scope, current)
        return any(isinstance(lead, dict) and lead.get("strategy_id") == match.group(3)
            and lead.get("url") == item.get("url")
            and lead.get("origin_record_sha256") == item.get("source_hash")
            and lead.get("read_state") in {"excerpt_only", "previously_read"}
            for lead in resolved.get("leads", []) if isinstance(resolved, dict))
    if source_kind == "own_question_search":
        if current.get("question") != item.get("question"):
            return False
        topic = validate_public_topic(current.get("public_topic"), current.get("public_topic_kind"))
        expected_url = public_topic_search_url(current.get("public_topic"), current.get("public_topic_kind"))
        if (topic is None or expected_url != item.get("url") or item.get("action_kind") != "link_discovery"
                or item.get("source_hash") != hashlib.sha256(
                    json.dumps(topic, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()):
            return False
        return True
    if source_kind == "own_question_material":
        if current.get("question") != item.get("question"):
            return False
        material = _question_material(current)
        return bool(material and material["url"] == item.get("url")
                    and material["sha256"] == item.get("source_hash")
                    and item.get("action_kind") == "link_discovery")
    if source_kind in {"agenda_follow_up", "agenda_follow_up_discovery"}:
        # Child wording may describe a narrower reading step. Identity remains
        # bound to the current root question revision and is checked again
        # against the exact parent result/source chain below.
        return True
    return False


def _question_sources(root: str | Path, scope: dict[str, Any],
                      question_index: dict[str, dict[str, Any]], limit: int, *,
                      conn: sqlite3.Connection | None = None,
                      scope_key: str | None = None,
                      growth: Any = None) -> list[dict[str, Any]]:
    """Prefer verified original source leads, then use safe topic discovery."""
    output = []
    source_reader = _load_module("question_sources")
    for question_id, question in question_index.items():
        if question.get("state") not in {"open", "partial"}:
            continue
        revision = question["revision"]
        text = question.get("question")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_QUESTION:
            continue
        read_urls = _completed_question_read_urls(root, scope, question_id, revision)
        resolved = (source_reader.resolve_question_leads(root, scope, question_id)
                    if QUESTION_SOURCE_LEADS_RELEASED else {"status": "no_source", "leads": []})
        leads = resolved.get("leads", []) if isinstance(resolved, dict) else []
        queued_lead = False
        for lead in leads if isinstance(leads, list) else []:
            if (not isinstance(lead, dict) or lead.get("read_state") not in {"excerpt_only", "previously_read"}
                    or not isinstance(lead.get("url"), str) or lead["url"] in read_urls
                    or not isinstance(lead.get("strategy_id"), str)
                    or not re.fullmatch(r"question-lead-[a-f0-9]{32}", lead["strategy_id"])
                    or not isinstance(lead.get("origin_record_sha256"), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", lead["origin_record_sha256"])):
                continue
            url = _https_url(lead["url"])
            if not url:
                continue
            source_kind = "own_question_lead"
            source_id = f"ownq-lead:{question_id}:{revision}:{lead['strategy_id']}"
            source_hash = lead["origin_record_sha256"]
            agenda_id = _item_id(source_kind, source_id, source_hash, None, revision, text, url,
                                 question_id=question_id)
            output.append({"agenda_id": agenda_id, "source_kind": source_kind,
                "action_kind": "public_read", "source_id": source_id, "source_hash": source_hash,
                "source_revision": revision, "candidate_id": None, "revision": None,
                "question": text.strip(), "url": url,
                "seed_source": f"agenda-own-question:v2:{question_id}:{revision}:{lead['strategy_id']}",
                "question_id": question_id, "question_revision": revision})
            queued_lead = True
            if len(output) >= limit:
                return output
        if queued_lead:
            continue
        if (QUESTION_ENTITY_SEARCH_RELEASED and conn is not None and scope_key is not None
                and growth is not None):
            reviews = _entity_review_seeds(conn, scope, scope_key, question_id, revision,
                                           text.strip(), question, growth, root)
            if reviews:
                output.extend(reviews[:max(0, limit - len(output))])
                if len(output) >= limit:
                    return output
                continue
        material = _question_material(question)
        if material and material["url"] in read_urls:
            material = None
        topic = validate_public_topic(question.get("public_topic"), question.get("public_topic_kind"))
        if material:
            url, source_hash = material["url"], material["sha256"]
            source_kind = "own_question_material"
            topic_key = hashlib.sha256(url.encode("utf-8")).hexdigest()
            source_id = f"ownq-material:{question_id}:{revision}:{topic_key}"
        elif topic:
            url = public_topic_search_url(topic[1], topic[0])
            source_hash = hashlib.sha256(json.dumps(topic, ensure_ascii=False,
                separators=(",", ":")).encode("utf-8")).hexdigest()
            source_kind = "own_question_search"
            topic_key = hashlib.sha256(json.dumps(topic, ensure_ascii=False,
                separators=(",", ":")).encode("utf-8")).hexdigest()
            source_id = f"ownq-search:{question_id}:{revision}:{topic[0]}:{topic_key}"
        else:
            continue
        agenda_id = _item_id(source_kind, source_id, source_hash, None, revision, text, url,
                             question_id=question_id)
        output.append({"agenda_id": agenda_id, "source_kind": source_kind,
            "action_kind": "link_discovery", "source_id": source_id, "source_hash": source_hash,
            "source_revision": revision, "candidate_id": None, "revision": None,
            "question": text.strip(), "url": url,
            "seed_source": f"agenda-own-question:v1:{question_id}:{revision}:{source_kind}:{topic_key}",
            "question_id": question_id, "question_revision": revision})
        if len(output) >= limit:
            return output
    return output


def _entity_review_seeds(conn: sqlite3.Connection, scope: dict[str, Any], scope_key: str,
                         question_id: str, revision: int, question_text: str,
                         question: dict[str, Any], growth: Any, root: str | Path) -> list[dict[str, Any]]:
    """Create one versioned review for an older read that predates entity search."""
    rows = conn.execute(f"""SELECT agenda_id,status,result_json,result_hash,source_kind,source_id,source_hash,
        source_revision,candidate_id,revision,question,url,action_kind,seed_source,question_id,question_revision
        FROM {TABLE} WHERE scope_key=? AND question_id=? AND question_revision=?
        AND action_kind='public_read' AND status IN ('learned','no_learning')
        ORDER BY updated_at DESC LIMIT ?""", (scope_key, question_id, revision, MAX_ITEMS)).fetchall()
    for row in rows:
        result = _decode_result(row[2], row[3])
        if (not isinstance(result, dict) or result.get("status") != row[1]
                or result.get("next_source") is not None
                or isinstance(result.get("entity_search_strategy"), dict)
                or result.get("question_id") not in {None, question_id}
                or result.get("question_revision") not in {None, revision}
                or result.get("question_progress") not in {None, "open", "partial"}):
            continue
        body_hash, url = result.get("source_sha256"), _https_url(row[11])
        if (not isinstance(body_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", body_hash)
                or result.get("source") != row[11] or not url):
            continue
        parent_item = {"agenda_id": row[0], "source_kind": row[4], "source_id": row[5],
            "source_hash": row[6], "source_revision": row[7], "candidate_id": row[8],
            "revision": row[9], "question": row[10], "url": row[11], "action_kind": row[12],
            "source": row[13], "question_id": row[14], "question_revision": row[15]}
        if (not _duplicate_origin_valid(conn, growth, scope, scope_key, result, require_current_revision=True)
                or not _current_item(conn, scope, scope_key, parent_item, growth,
                                     question_index={question_id: question})):
            continue
        url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()
        source_id = f"agenda_entity_review:{question_id}:{revision}:{url_hash}:{body_hash}:v1"
        if conn.execute(f"SELECT 1 FROM {TABLE} WHERE scope_key=? AND source_kind='agenda_entity_review' "
                        "AND source_id=? LIMIT 1", (scope_key, source_id)).fetchone():
            continue
        agenda_id = _item_id("agenda_entity_review", source_id, body_hash, None, revision,
                             question_text, url, question_id=question_id)
        return [{"agenda_id": agenda_id, "source_kind": "agenda_entity_review",
            "action_kind": "public_read", "source_id": source_id, "source_hash": body_hash,
            "source_revision": revision, "candidate_id": None, "revision": None,
            "question": question_text, "url": url,
            "seed_source": f"agenda-entity-review:{agenda_id}:v1",
            "question_id": question_id, "question_revision": revision,
            "parent_source_sha256": body_hash}]
    return []


def _public_urls(event: dict[str, Any]) -> list[str]:
    facts = event.get("facts")
    if not isinstance(facts, str) or not facts.strip():
        return []
    found = []
    for match in _URL.findall(facts):
        candidate = match.rstrip(_TRAILING_URL_PUNCTUATION)
        checked = _https_url(candidate)
        if checked and checked not in found:
            found.append(checked)
        if len(found) >= 4:
            break
    return found


def _candidate_events(conn: sqlite3.Connection, growth: Any, scope: dict[str, Any],
                      scope_key: str, item: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
    candidate = growth.get_candidate(conn, scope, item["candidate_id"], read_only=True)
    if (candidate is None or candidate.get("revision") != item["revision"]
            or candidate.get("state") not in {"candidate", "trial", "retained"}
            or candidate.get("review_required") is True):
        return None
    metadata = candidate.get("metadata")
    if not isinstance(metadata, dict):
        return None
    refs = [{"event_id": metadata.get("source_event_id"), "source_hash": metadata.get("source_hash")}]
    evidence = metadata.get("evidence_refs", [])
    if not isinstance(evidence, list) or len(evidence) > 6:
        return None
    refs.extend(evidence)
    events: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    try:
        for ref in refs:
            if (not isinstance(ref, dict) or set(ref) != {"event_id", "source_hash"}
                    or not isinstance(ref["event_id"], str) or not isinstance(ref["source_hash"], str)):
                return None
            key = (ref["event_id"], ref["source_hash"])
            if key in seen:
                return None
            seen.add(key)
            event = growth._validate_source(conn, scope_key, *key)
            if event.get("event_kind") not in {"chat", "desktop"}:
                continue
            events.append(event)
    except Exception:
        return None
    return (events, candidate) if events else None


def _item_id(source_kind: str, source_id: str, source_hash: str, candidate_id: str | None,
             revision: int, question: str, url: str, *, question_id: str | None = None) -> str:
    parts = [source_kind, source_id, source_hash, candidate_id, revision]
    if question_id is not None:
        parts.append(question_id)
    parts.extend([question.strip(), hashlib.sha256(url.encode("utf-8")).hexdigest()])
    identity = json.dumps(parts,
                          ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]


def _seed_source(agenda_id: str, source_kind: str, source_hash: str, revision: int) -> str:
    return f"agenda:v1:{agenda_id}:{source_kind}:{source_hash}:{revision}"


def _candidate_sources(conn: sqlite3.Connection, scope: dict[str, Any], scope_key: str,
                       growth: Any, limit: int) -> list[dict[str, Any]]:
    output = []
    for state in ("candidate", "trial", "retained"):
        try:
            candidates = growth.list_candidates(conn, scope, state=state, limit=MAX_ITEMS, read_only=True)
        except Exception:
            continue
        for candidate in candidates:
            if not isinstance(candidate, dict) or candidate.get("review_required") is True:
                continue
            checked = _candidate_events(conn, growth, scope, scope_key, candidate)
            if checked is None:
                continue
            events, current = checked
            public_count = 0
            for event in events:
                for url in _public_urls(event):
                    public_count += 1
                    summary = current.get("summary")
                    if not isinstance(summary, str) or not summary.strip():
                        continue
                    topic = " ".join(summary.split())[:170]
                    question = f"围绕这条公开材料，进一步核实“{topic}”的依据与限制。"
                    if len(question) > MAX_QUESTION:
                        question = question[:MAX_QUESTION]
                    event_id = event["event_id"]
                    digest = event["source_hash"]
                    cid, revision = current["candidate_id"], current["revision"]
                    aid = _item_id("chat_public_url", event_id, digest, cid, revision, question, url)
                    output.append({"agenda_id": aid, "source_kind": "chat_public_url",
                        "action_kind": "public_read", "source_id": event_id, "source_hash": digest, "source_revision": revision,
                        "candidate_id": cid, "revision": revision, "question": question, "url": url,
                        "seed_source": _seed_source(aid, "chat", digest, revision)})
                    if len(output) >= limit:
                        return output
            if public_count == 0:
                metadata = current.get("metadata") or {}
                event_id, digest = metadata.get("source_event_id"), metadata.get("source_hash")
                if isinstance(event_id, str) and isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest):
                    cid, revision = current["candidate_id"], current["revision"]
                    question = "核对当前候选的版本、适用范围与试用窗口；到期或达到使用上限时转回待复核。"
                    aid = _item_id("chat_local", event_id, digest, cid, revision, question, "")
                    output.append({"agenda_id": aid, "source_kind": "chat_local",
                        "action_kind": "trial_reconcile", "source_id": event_id, "source_hash": digest,
                        "source_revision": revision, "candidate_id": cid, "revision": revision,
                        "question": question, "url": "",
                        "seed_source": f"agenda-local:v1:{aid}:{digest}:{revision}"})
                    if len(output) >= limit:
                        return output
    return output


def _daily_getter(root: Path, scope: dict[str, Any], day: str,
                  supplied: Callable[..., dict[str, Any]] | None) -> dict[str, Any] | None:
    getter = supplied
    if getter is None:
        try:
            module = _load_module("daily_learning")
            getter = module.get_day
        except Exception:
            return None
    try:
        result = getter(root, scope, day)
    except Exception:
        return None
    return result if isinstance(result, dict) else None


def _legacy_daily_source(conn: sqlite3.Connection, scope: dict[str, Any], scope_key: str,
                         growth: Any, day: str, current: dict[str, Any]) -> dict[str, Any] | None:
    """Adapt pre-attempt-json daily follow-ups through their original source row."""
    if current.get("status") not in {"learned", "no_learning"}:
        return None
    question = current.get("follow_up_question")
    url = _https_url(current.get("source"))
    digest, event_id, event_hash = (current.get("source_sha256"), current.get("event_id"), current.get("event_hash"))
    candidate_id, revision = current.get("candidate_id"), current.get("revision")
    if (not isinstance(question, str) or not question.strip() or not url
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or not isinstance(event_id, str) or not isinstance(event_hash, str)
            or not isinstance(candidate_id, str) or type(revision) is not int):
        return None
    try:
        event = growth._validate_source(conn, scope_key, event_id, event_hash)
    except Exception:
        return None
    facts = event.get("facts")
    if (event.get("event_kind") != "exploration" or not isinstance(facts, str)
            or f"公开来源：{url}" not in facts or f"正文SHA-256：{digest}" not in facts):
        return None
    candidate = growth.get_candidate(conn, scope, candidate_id, read_only=True)
    metadata = candidate.get("metadata") if isinstance(candidate, dict) else None
    if (candidate is None or candidate.get("revision") != revision
            or candidate.get("state") not in {"candidate", "trial", "retained"}
            or candidate.get("review_required") is True
            or not isinstance(metadata, dict) or metadata.get("source_event_id") != event_id
            or metadata.get("source_hash") != event_hash):
        return None
    question = " ".join(question.split())[:MAX_QUESTION]
    source_id = f"daily_legacy:{day}:{event_id}"
    aid = _item_id("daily_legacy_follow_up", source_id, digest, candidate_id, revision, question, url)
    return {"agenda_id": aid, "source_kind": "daily_legacy_follow_up", "action_kind": "public_read",
            "source_id": source_id, "source_hash": digest, "source_revision": revision,
            "candidate_id": candidate_id, "revision": revision, "question": question, "url": url,
            "seed_source": _seed_source(aid, "daily_legacy", digest, revision)}


def _daily_entity_source_id(attempt: dict[str, Any]) -> tuple[str, str, str] | None:
    next_source = attempt.get("next_source")
    proof = next_source.get("proof") if isinstance(next_source, dict) else None
    parent_hash = attempt.get("source_sha256")
    url = _https_url(next_source.get("url")) if isinstance(next_source, dict) else None
    source_url = attempt.get("source_url")
    strategy = attempt.get("entity_search_strategy")
    if (not QUESTION_ENTITY_SEARCH_RELEASED or not isinstance(next_source, dict)
            or set(next_source) != {"question", "source", "url", "proof"}
            or not isinstance(next_source.get("question"), str) or not next_source["question"].strip()
            or not isinstance(parent_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", parent_hash)
            or not isinstance(source_url, str) or not _https_url(source_url)
            or not isinstance(strategy, dict)
            or strategy != {"version": "v1", "source_sha256": parent_hash, "outcome": "candidate_validated"}
            or not _valid_entity_search_proof(proof, url=url, parent_url=source_url, parent_hash=parent_hash)
            or next_source.get("source") != "public-entity-search:" + proof["strategy_id"]):
        return None
    strategy_hash = hashlib.sha256(proof["strategy_id"].encode("utf-8")).hexdigest()[:32]
    url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()
    source_id = f"daily_entity_search:{parent_hash}:{strategy_hash}:{url_hash}:v1"
    return source_id, url, parent_hash


def _verified_daily_entity_attempt(conn: sqlite3.Connection, scope_key: str,
                                   source_id: str, url: str, parent_hash: str,
                                   attempt_pointer: str) -> dict[str, Any] | None:
    match = re.fullmatch(r"daily_entity_search:([a-f0-9]{64}):([a-f0-9]{32}):([a-f0-9]{64}):v1",
                         source_id)
    pointer = re.fullmatch(r"daily-entity-search:v1:(\d{4}-\d{2}-\d{2}):(\d+):([a-f0-9]{64})",
                           attempt_pointer or "")
    if (not match or match.group(1) != parent_hash
            or match.group(3) != hashlib.sha256(url.encode("utf-8")).hexdigest()
            or not pointer or int(pointer.group(2)) < 1):
        return None
    daily = _load_module("daily_learning")
    row = conn.execute("SELECT attempts_json FROM companion_daily_learning WHERE scope_key=? AND day=?",
                       (scope_key, pointer.group(1))).fetchone()
    try:
        attempts = json.loads(row[0]) if row and row[0] else []
    except (TypeError, json.JSONDecodeError):
        return None
    attempt = next((entry for entry in attempts if isinstance(entry, dict)
                    and entry.get("attempt_no") == int(pointer.group(2))
                    and entry.get("result_hash") == pointer.group(3)), None) if isinstance(attempts, list) else None
    if (not isinstance(attempt, dict) or attempt.get("status") not in {"learned", "no_learning"}
            or daily._daily_attempt_hash(attempt) != pointer.group(3)):
        return None
    attempt_table = "companion_daily_learning_attempts"
    tables = {entry[0] for entry in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if attempt_table in tables:
        stored = conn.execute(
            f"SELECT status,source_url,source_sha256,next_source_json FROM {attempt_table} "
            "WHERE scope_key=? AND day=? AND attempt_no=?",
            (scope_key, pointer.group(1), int(pointer.group(2)))).fetchone()
        if (not stored or stored[0] != attempt.get("status") or stored[1] != attempt.get("source_url")
                or stored[2] != attempt.get("source_sha256")
                or (json.loads(stored[3]) if stored[3] else None) != attempt.get("next_source")):
            return None
    verified = _daily_entity_source_id(attempt)
    if (not verified or verified[0] != source_id or verified[1] != url
            or attempt.get("source_sha256") != parent_hash):
        return None
    return attempt


def _daily_entity_follow_up_item(conn: sqlite3.Connection, scope: dict[str, Any], scope_key: str,
                                 day: str, attempt: dict[str, Any]) -> dict[str, Any] | None:
    identity = _daily_entity_source_id(attempt)
    if not identity:
        return None
    source_id, url, parent_hash = identity
    result_hash = attempt.get("result_hash")
    attempt_no = attempt.get("attempt_no")
    if (not isinstance(result_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", result_hash)
            or type(attempt_no) is not int or attempt_no < 1):
        return None
    pointer = f"daily-entity-search:v1:{day}:{attempt_no}:{result_hash}"
    persisted = _verified_daily_entity_attempt(conn, scope_key, source_id, url, parent_hash, pointer)
    if persisted is None or persisted.get("result_hash") != attempt.get("result_hash"):
        return None
    candidate_id, revision = persisted.get("candidate_id"), persisted.get("revision")
    if candidate_id:
        growth = _load_module("growth_store")
        candidate = growth.get_candidate(conn, scope, candidate_id, read_only=True)
        if (candidate is None or candidate.get("revision") != revision
                or candidate.get("state") not in {"candidate", "trial", "retained"}
                or candidate.get("review_required") is True):
            return None
        event_id, event_hash = persisted.get("event_id"), persisted.get("event_hash")
        try:
            growth._validate_source(conn, scope_key, event_id, event_hash)
        except Exception:
            return None
    question = " ".join(persisted["next_source"]["question"].split())[:MAX_QUESTION]
    source_revision = revision if type(revision) is int else 1
    aid = _item_id("daily_entity_follow_up", source_id, parent_hash, candidate_id,
                   source_revision, question, url)
    return {"agenda_id": aid, "source_kind": "daily_entity_follow_up",
        "action_kind": "link_discovery", "source_id": source_id,
        "source_hash": parent_hash, "source_revision": source_revision,
        "candidate_id": candidate_id, "revision": revision, "question": question, "url": url,
        "seed_source": pointer}


def _daily_sources(conn: sqlite3.Connection, root: Path, scope: dict[str, Any], scope_key: str,
                   growth: Any, now: datetime, limit: int,
                   daily_getter: Callable[..., dict[str, Any]] | None) -> list[dict[str, Any]]:
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    daily_table = "companion_daily_learning"
    if daily_table not in tables:
        return []
    rows = conn.execute(f"SELECT day FROM {daily_table} WHERE scope_key=? ORDER BY day DESC LIMIT 60",
                        (scope_key,)).fetchall()
    output = []
    seen = set()
    for (day,) in rows:
        current = _daily_getter(root, scope, day, daily_getter)
        if not current or current.get("status") not in {"learned", "no_learning"}:
            continue
        day_item_count = len(output)
        for attempt in current.get("attempts_detail", []):
            if not isinstance(attempt, dict) or attempt.get("status") not in {"learned", "no_learning"}:
                continue
            next_source = attempt.get("next_source")
            if isinstance(next_source, dict) and "proof" in next_source:
                entity_item = _daily_entity_follow_up_item(conn, scope, scope_key, day, attempt)
                if entity_item is not None:
                    identity = (entity_item["source_id"], entity_item["source_hash"],
                                entity_item["question"], entity_item["url"])
                    if identity not in seen:
                        seen.add(identity)
                        output.append(entity_item)
                        if len(output) >= limit:
                            return output
                continue
            question = attempt.get("follow_up_question")
            if (not isinstance(next_source, dict) or set(next_source) != {"question", "source", "url"}
                    or not isinstance(next_source.get("question"), str)
                    or not isinstance(next_source.get("source"), str)):
                continue
            url = _https_url(next_source.get("url"))
            parent_hash = attempt.get("source_sha256")
            source_text = next_source["source"]
            match = re.fullmatch(r"daily_link:([a-f0-9]{64}):([a-f0-9]{64})", source_text)
            if (not url or not isinstance(parent_hash, str) or not match
                    or match.group(1) != parent_hash
                    or match.group(2) != hashlib.sha256(url.encode("utf-8")).hexdigest()):
                continue
            attempt_no = attempt.get("attempt_no")
            if type(attempt_no) is not int or attempt_no < 1:
                continue
            saved = conn.execute(f"SELECT attempts_json FROM {daily_table} WHERE scope_key=? AND day=?",
                                 (scope_key, day)).fetchone()
            try:
                details = json.loads(saved[0]) if saved and saved[0] else []
            except (TypeError, json.JSONDecodeError):
                details = []
            persisted = next((entry for entry in details if isinstance(entry, dict)
                              and entry.get("attempt_no") == attempt_no), None) if isinstance(details, list) else None
            if (not persisted or persisted.get("status") not in {"learned", "no_learning"}
                    or persisted.get("source_sha256") != parent_hash
                    or persisted.get("next_source") != next_source):
                continue
            if persisted.get("event_id") and persisted.get("event_hash"):
                try:
                    growth._validate_source(conn, scope_key, persisted["event_id"], persisted["event_hash"])
                except Exception:
                    continue
            if persisted.get("candidate_id"):
                candidate = growth.get_candidate(conn, scope, persisted["candidate_id"], read_only=True)
                if (candidate is None or candidate.get("revision") != persisted.get("revision")
                        or candidate.get("state") not in {"candidate", "trial", "retained"}
                        or candidate.get("review_required") is True):
                    continue
            follow_up = (persisted.get("follow_up_question") if isinstance(persisted.get("follow_up_question"), str)
                         and persisted["follow_up_question"].strip() else next_source["question"])
            follow_up = " ".join(follow_up.split())[:MAX_QUESTION]
            if not follow_up:
                continue
            source_id = f"daily_link:{parent_hash}:{match.group(2)}"
            identity = (source_id, parent_hash, follow_up, url)
            if identity in seen:
                continue
            seen.add(identity)
            candidate_id, revision = persisted.get("candidate_id"), persisted.get("revision")
            source_revision = revision if type(revision) is int else 1
            aid = _item_id("daily_follow_up", source_id, parent_hash, candidate_id,
                           source_revision, follow_up, url)
            output.append({"agenda_id": aid, "source_kind": "daily_follow_up",
                "source_id": source_id, "source_hash": parent_hash,
                "source_revision": source_revision, "candidate_id": candidate_id,
                "revision": revision, "question": follow_up, "url": url,
                "seed_source": _seed_source(aid, "daily", parent_hash, source_revision)})
            if len(output) >= limit:
                return output
        if len(output) == day_item_count:
            legacy = _legacy_daily_source(conn, scope, scope_key, growth, day, current)
            if legacy is not None:
                identity = (legacy["source_id"], legacy["source_hash"], legacy["question"], legacy["url"])
                if identity not in seen:
                    seen.add(identity)
                    output.append(legacy)
                    if len(output) >= limit:
                        return output
    return output


def _agenda_lineage_urls(conn: sqlite3.Connection, scope_key: str, agenda_id: str) -> list[str] | None:
    urls: list[str] = []
    seen: set[str] = set()
    current_id = agenda_id
    for _ in range(5):
        if current_id in seen:
            return None
        seen.add(current_id)
        row = conn.execute(f"SELECT source_kind,source_id,url,source_hash,seed_source FROM {TABLE} "
                           "WHERE scope_key=? AND agenda_id=?",
                           (scope_key, current_id)).fetchone()
        if row is None:
            return None
        source_kind, source_id, url, source_hash, seed_source = row
        if isinstance(url, str) and _https_url(url) and url not in urls:
            urls.append(url)
        if source_kind == "agenda_follow_up":
            match = re.fullmatch(r"agenda_link:([a-f0-9]{32}):[a-f0-9]{64}:[a-f0-9]{64}", source_id or "")
            if not match:
                return None
            current_id = match.group(1)
        elif source_kind == "agenda_follow_up_discovery":
            match = re.fullmatch(r"agenda_discovery:([a-f0-9]{32}):[a-f0-9]{64}:link-discovery-v[12]", source_id or "")
            if not match:
                return None
            current_id = match.group(1)
        elif source_kind == "agenda_entity_follow_up":
            match = re.fullmatch(r"agenda_entity_search:([a-f0-9]{32}):[a-f0-9]{64}:[a-f0-9]{32}:[a-f0-9]{64}", source_id or "")
            if not match:
                return None
            current_id = match.group(1)
        elif source_kind == "daily_entity_follow_up":
            attempt = _verified_daily_entity_attempt(conn, scope_key, source_id or "", url or "",
                                                      source_hash or "", seed_source or "")
            source_url = attempt.get("source_url") if isinstance(attempt, dict) else None
            if not isinstance(source_url, str) or not _https_url(source_url):
                return None
            if source_url not in urls:
                urls.append(source_url)
            return urls
        else:
            return urls
    return None


def _discovery_question(parent: dict[str, Any], result: dict[str, Any]) -> str | None:
    if (parent.get("action_kind") != "public_read"
            or parent.get("source_kind") == "agenda_follow_up_discovery"
            or result.get("next_source") is not None):
        return None
    question = result.get("follow_up_question")
    if isinstance(question, str) and question.strip():
        return " ".join(question.split())[:MAX_QUESTION]
    if parent.get("source_kind") in {"daily_follow_up", "daily_legacy_follow_up"}:
        question = parent.get("question")
        if isinstance(question, str) and question.strip():
            return " ".join(question.split())[:MAX_QUESTION]
    return None


def _valid_entity_search_proof(proof: Any, *, url: str, parent_url: str,
                               parent_hash: str) -> bool:
    """Check the compact proof produced after validating an entity in public text."""
    if not QUESTION_ENTITY_SEARCH_RELEASED or not isinstance(proof, dict):
        return False
    expected_fields = {"status", "kind", "strategy", "strategy_id", "query", "url",
                       "search_endpoint", "source_url", "source_sha256", "evidence_kind"}
    if set(proof) != expected_fields:
        return False
    query = proof.get("query")
    if (proof.get("status") != "candidate_validated" or proof.get("kind") != "public_entity_search"
            or proof.get("strategy") != "nasa_home_search" or proof.get("evidence_kind") != "discovery"
            or proof.get("search_endpoint") != "https://science.nasa.gov/"
            or proof.get("url") != url or proof.get("source_url") != parent_url
            or proof.get("source_sha256") != parent_hash
            or not isinstance(query, str) or not query or len(query) > 100
            or " ".join(query.split()) != query):
        return False
    from urllib.parse import quote
    canonical = "https://science.nasa.gov/?search=" + quote(query, safe="")
    identity = {"source_url": parent_url, "source_sha256": parent_hash,
                "query": query, "search_url": canonical}
    expected_id = "public-entity-search-" + hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:32]
    return (url == canonical and isinstance(parent_hash, str)
            and re.fullmatch(r"[a-f0-9]{64}", parent_hash)
            and proof.get("strategy_id") == expected_id)


def _agenda_followups(conn: sqlite3.Connection, scope: dict[str, Any], scope_key: str,
                     growth: Any, limit: int,
                     question_index: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    rows = conn.execute(f"""SELECT agenda_id,status,result_json,result_hash,source_kind,source_id,source_hash,
        source_revision,candidate_id,revision,question,url,action_kind,seed_source,question_id,question_revision FROM {TABLE}
        WHERE scope_key=? AND status IN ('learned','no_learning') AND result_json IS NOT NULL
        ORDER BY updated_at DESC LIMIT ?""", (scope_key, MAX_ITEMS)).fetchall()
    output = []
    seen = set()
    for (parent_id, status, result_json, result_hash, source_kind, source_id, source_hash,
         source_revision, candidate_id, revision, parent_question, parent_url, action_kind, seed_source,
         question_id, question_revision) in rows:
        result = _decode_result(result_json, result_hash)
        parent_item = {"agenda_id": parent_id, "source_kind": source_kind, "source_id": source_id,
                       "source_hash": source_hash, "source_revision": source_revision,
                       "candidate_id": candidate_id, "revision": revision, "question": parent_question,
                       "url": parent_url, "action_kind": action_kind, "source": seed_source,
                       "question_id": question_id, "question_revision": question_revision}
        if (result is None or result.get("status") != status
                or not _duplicate_origin_valid(conn, growth, scope, scope_key, result,
                                               require_current_revision=True)
                or not _current_item(conn, scope, scope_key, parent_item, growth,
                                     question_index=question_index)):
            continue
        next_source = result.get("next_source")
        discovery_question = _discovery_question(parent_item, result)
        entity_review_pending = (QUESTION_ENTITY_SEARCH_RELEASED and question_id is not None
            and action_kind == "public_read" and next_source is None
            and not isinstance(result.get("entity_search_strategy"), dict)
            and (question_index or {}).get(question_id, {}).get("state") in {"open", "partial"})
        if entity_review_pending:
            # The new versioned review is the sole re-read for this historical
            # source; do not enqueue the generic follow-up discovery beside it.
            discovery_question = None
        if (next_source is None and discovery_question and _https_url(parent_url)
                and isinstance(result.get("source_sha256"), str)
                and re.fullmatch(r"[a-f0-9]{64}", result["source_sha256"])):
            lineage_urls = _agenda_lineage_urls(conn, scope_key, parent_id)
            source_revision_for_discovery = revision if type(revision) is int else source_revision
            if lineage_urls is not None and len(lineage_urls) < 4 and type(source_revision_for_discovery) is int:
                discovery_source_id = (f"agenda_discovery:{parent_id}:{result_hash}:{_DISCOVERY_VERSION}")
                discovery_id = _item_id("agenda_follow_up_discovery", discovery_source_id,
                    result["source_sha256"], candidate_id, source_revision_for_discovery,
                    discovery_question, parent_url, question_id=question_id)
                output.append({"agenda_id": discovery_id, "source_kind": "agenda_follow_up_discovery",
                    "action_kind": "link_discovery", "source_id": discovery_source_id,
                    "source_hash": result["source_sha256"], "source_revision": source_revision_for_discovery,
                    "candidate_id": candidate_id, "revision": revision,
                    "question": discovery_question, "url": parent_url,
                    "seed_source": f"agenda-discovery:{discovery_id}:{result_hash}:{_DISCOVERY_VERSION}",
                    "question_id": question_id, "question_revision": question_revision})
                if len(output) >= limit:
                    return output
        entity_proof = next_source.get("proof") if isinstance(next_source, dict) else None
        if entity_proof is not None:
            entity_url = _https_url(next_source.get("url"))
            parent_body_hash = result.get("source_sha256")
            entity_question = next_source.get("question")
            if (status not in {"learned", "no_learning"} or action_kind != "public_read" or not entity_url
                    or not isinstance(entity_question, str) or not entity_question.strip()
                    or not isinstance(parent_body_hash, str)
                    or not _valid_entity_search_proof(entity_proof, url=entity_url,
                        parent_url=parent_url, parent_hash=parent_body_hash)):
                continue
            lineage_urls = _agenda_lineage_urls(conn, scope_key, parent_id)
            if lineage_urls is None or len(lineage_urls) >= 4 or entity_url in lineage_urls:
                continue
            candidate_id, revision = result.get("candidate_id"), result.get("revision")
            if candidate_id:
                candidate = growth.get_candidate(conn, scope, candidate_id, read_only=True)
                if (candidate is None or candidate.get("revision") != revision
                        or candidate.get("state") not in {"candidate", "trial", "retained"}
                        or candidate.get("review_required") is True):
                    continue
                try:
                    growth._validate_source(conn, scope_key, result.get("event_id"), result.get("event_hash"))
                except Exception:
                    continue
            strategy_hash = hashlib.sha256(entity_proof["strategy_id"].encode("utf-8")).hexdigest()
            url_hash = hashlib.sha256(entity_url.encode("utf-8")).hexdigest()
            source_id = f"agenda_entity_search:{parent_id}:{result_hash}:{strategy_hash[:32]}:{url_hash}"
            question = " ".join(entity_question.split())[:MAX_QUESTION]
            source_revision = revision if type(revision) is int else source_revision
            aid = _item_id("agenda_entity_follow_up", source_id, parent_body_hash, candidate_id,
                           source_revision, question, entity_url, question_id=question_id)
            output.append({"agenda_id": aid, "source_kind": "agenda_entity_follow_up",
                "action_kind": "link_discovery", "source_id": source_id,
                "source_hash": parent_body_hash, "source_revision": source_revision,
                "candidate_id": candidate_id, "revision": revision, "question": question,
                "url": entity_url,
                "seed_source": f"agenda-entity-search:{aid}:{result_hash}:{entity_proof['strategy_id']}",
                "question_id": question_id, "question_revision": question_revision,
                "entity_search_proof": entity_proof})
            if len(output) >= limit:
                return output
            continue
        if (not isinstance(next_source, dict) or set(next_source) != {"question", "source", "url"}
                or not isinstance(next_source.get("question"), str)
                or not isinstance(next_source.get("source"), str)):
            continue
        url = _https_url(next_source.get("url"))
        parent_hash = result.get("source_sha256")
        link = re.fullmatch(r"daily_link:([a-f0-9]{64}):([a-f0-9]{64})", next_source["source"])
        own_question_link = re.fullmatch(r"own-question-link:([a-f0-9]{16}):(\d+):([a-f0-9]{64})",
                                         next_source["source"])
        if question_id:
            own_question_link_valid = bool(own_question_link
                and own_question_link.group(1) == hashlib.sha256(question_id.encode("utf-8")).hexdigest()[:16]
                and own_question_link.group(2) == str(question_revision)
                and own_question_link.group(3) == hashlib.sha256((url or "").encode("utf-8")).hexdigest())
        else:
            own_question_link_valid = False
        if (status not in {"learned", "no_learning"} or not url or not isinstance(parent_hash, str)
                or not re.fullmatch(r"[a-f0-9]{64}", parent_hash)
                or not ((link and link.group(1) == parent_hash
                         and link.group(2) == hashlib.sha256(url.encode("utf-8")).hexdigest())
                        or own_question_link_valid)):
            continue
        lineage_urls = _agenda_lineage_urls(conn, scope_key, parent_id)
        if lineage_urls is None or len(lineage_urls) >= 4 or url in lineage_urls:
            continue
        candidate_id, revision = result.get("candidate_id"), result.get("revision")
        if candidate_id:
            candidate = growth.get_candidate(conn, scope, candidate_id, read_only=True)
            if (candidate is None or candidate.get("revision") != revision
                    or candidate.get("state") not in {"candidate", "trial", "retained"}
                    or candidate.get("review_required") is True):
                continue
            try:
                growth._validate_source(conn, scope_key, result.get("event_id"), result.get("event_hash"))
            except Exception:
                continue
        elif result.get("event_id") or result.get("event_hash"):
            if not result.get("event_id") or not result.get("event_hash"):
                continue
            try:
                growth._validate_source(conn, scope_key, result["event_id"], result["event_hash"])
            except Exception:
                continue
        question = " ".join(next_source["question"].split())[:MAX_QUESTION]
        if not question:
            continue
        url_hash = link.group(2) if link else own_question_link.group(3)
        source_id = f"agenda_link:{parent_id}:{parent_hash}:{url_hash}"
        identity = (source_id, parent_hash, candidate_id, revision, question, url)
        if identity in seen:
            continue
        seen.add(identity)
        source_revision = revision if type(revision) is int else 1
        aid = _item_id("agenda_follow_up", source_id, parent_hash, candidate_id,
                       source_revision, question, url, question_id=question_id)
        output.append({"agenda_id": aid, "source_kind": "agenda_follow_up",
            "source_id": source_id, "source_hash": parent_hash, "source_revision": source_revision,
            "candidate_id": candidate_id, "revision": revision, "question": question,
            "url": url, "seed_source": _seed_source(aid, "agenda", parent_hash, source_revision),
            "question_id": question_id, "question_revision": question_revision})
        if len(output) >= limit:
            return output
    return output


def _row_item(row: tuple[Any, ...], *, now: str | datetime | None = None) -> dict[str, Any]:
    keys = ("agenda_id", "source_kind", "source_id", "source_hash", "source_revision",
            "candidate_id", "revision", "question", "url", "status", "attempt_count",
            "lease_until", "updated_at", "result_json", "action_kind", "last_trigger_id", "started_at",
            "question_id", "question_revision", "last_progress_at", "attempt_history_json", "result_hash")
    value = dict(zip(keys, row))
    try:
        decoded = json.loads(value.pop("result_json")) if value.get("result_json") else None
        if isinstance(decoded, dict) and decoded.get("_reading_reflection_checkpoint") == 1:
            value["last_result"] = None
        else:
            value["last_result"] = decoded
    except (TypeError, json.JSONDecodeError):
        value["last_result"] = {"status": "result_unreadable"}
        value.pop("result_json", None)
    history_raw = value.pop("attempt_history_json", None)
    history = _decode_attempt_history(history_raw, value)
    value["attempt_history"] = history if history is not None else []
    if history is None:
        value["attempt_history_status"] = "unverified"
    value["item_id"] = value["agenda_id"]
    if value.get("action_kind") in {"trial_reconcile", "question_clue_review", "question_revisit"}:
        value["url"] = None
    elif value.get("action_kind") == "link_discovery" or value.get("source_kind") == "agenda_entity_review":
        value["parent_source_sha256"] = value.get("source_hash")
    if value.get("status") in {"claimed", "running"}:
        try:
            expired = not value.get("lease_until") or _now(value["lease_until"]) <= _now(now)
        except AgendaError:
            expired = True
        if expired:
            value["status"] = "retryable"
            value["lifecycle"] = "lease_expired"
            value["resumable"] = True
    return value


def _read_rows(conn: sqlite3.Connection, scope_key: str, *, limit: int = MAX_ITEMS,
               now: str | datetime | None = None) -> list[dict[str, Any]]:
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({TABLE})")}
    trigger_column = "last_trigger_id" if "last_trigger_id" in columns else "NULL AS last_trigger_id"
    started_column = "started_at" if "started_at" in columns else "NULL AS started_at"
    question_column = "question_id" if "question_id" in columns else "NULL AS question_id"
    question_revision_column = "question_revision" if "question_revision" in columns else "NULL AS question_revision"
    progress_column = "last_progress_at" if "last_progress_at" in columns else "NULL AS last_progress_at"
    history_column = "attempt_history_json" if "attempt_history_json" in columns else "NULL AS attempt_history_json"
    result_hash_column = "result_hash" if "result_hash" in columns else "NULL AS result_hash"
    rows = conn.execute(f"""SELECT agenda_id,source_kind,source_id,source_hash,source_revision,
        candidate_id,revision,question,url,status,attempt_count,lease_until,updated_at,result_json,action_kind,
        {trigger_column},{started_column},{question_column},{question_revision_column},{progress_column},{history_column},{result_hash_column}
        FROM {TABLE} WHERE scope_key=? ORDER BY
        CASE status WHEN 'ready' THEN 0 WHEN 'retryable' THEN 1 WHEN 'running' THEN 2 WHEN 'claimed' THEN 3 ELSE 4 END,
        updated_at DESC,agenda_id LIMIT ?""", (scope_key, limit)).fetchall()
    return [_row_item(row, now=now) for row in rows]


def _decode_result(result_json: str | None, expected_hash: str | None) -> dict[str, Any] | None:
    try:
        value = json.loads(result_json) if result_json else None
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict) or not isinstance(expected_hash, str):
        return None
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    actual_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return value if actual_hash == expected_hash else None


def _history_summary_hash(entry: dict[str, Any]) -> str:
    payload = {key: value for key, value in entry.items() if key != "summary_hash"}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _decode_attempt_history(raw: str | None, item: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Validate bounded, same-row attempt summaries without exposing raw results."""
    if raw is None:
        return []
    try:
        entries = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(entries, list) or len(entries) > 3:
        return None
    allowed = {"attempt_no", "trigger_id", "started_at", "completed_at", "status", "reason",
               "action_kind", "source", "source_sha256", "question_id", "question_revision",
               "result_hash", "model_failure", "summary_hash"}
    seen: set[tuple[Any, ...]] = set()
    output: list[dict[str, Any]] = []
    for entry in entries:
        required = {"attempt_no", "trigger_id", "started_at", "completed_at", "status", "action_kind",
                    "source", "source_sha256", "question_id", "question_revision", "result_hash", "summary_hash"}
        if not isinstance(entry, dict) or not required.issubset(entry) or not set(entry).issubset(allowed):
            return None
        attempt_no = entry.get("attempt_no")
        if type(attempt_no) is not int or not 1 <= attempt_no <= 3:
            return None
        if (not isinstance(entry.get("status"), str)
                or entry["status"] not in {"learned", "no_learning", "source_unreadable", "failed",
                                           "updated", "no_work", "stale"}
                or not isinstance(entry.get("action_kind"), str)
                or entry.get("action_kind") != item.get("action_kind")
                or entry.get("source") != item.get("url")
                or (entry.get("question_id") is not None and not isinstance(entry.get("question_id"), str))
                or entry.get("question_id") != item.get("question_id")
                or (entry.get("question_revision") is not None and type(entry.get("question_revision")) is not int)
                or entry.get("question_revision") != item.get("question_revision")):
            return None
        if (entry.get("started_at") is not None and
                (not isinstance(entry["started_at"], str) or len(entry["started_at"]) > 80)):
            return None
        if not isinstance(entry.get("completed_at"), str) or len(entry["completed_at"]) > 80:
            return None
        try:
            if entry.get("started_at") is not None:
                _now(entry["started_at"])
            _now(entry["completed_at"])
        except AgendaError:
            return None
        if entry.get("reason") is not None and (not isinstance(entry["reason"], str) or len(entry["reason"]) > 256):
            return None
        trigger_id = entry.get("trigger_id")
        if trigger_id is not None and (not isinstance(trigger_id, str) or not _safe_trigger_id(trigger_id)):
            return None
        source_hash = entry.get("source_sha256")
        if source_hash is not None and (not isinstance(source_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", source_hash)):
            return None
        result_hash = entry.get("result_hash")
        summary_hash = entry.get("summary_hash")
        if (not isinstance(result_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", result_hash)
                or not isinstance(summary_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", summary_hash)
                or _history_summary_hash(entry) != summary_hash):
            return None
        if entry.get("model_failure") is not None:
            try:
                _safe_result({"status": entry["status"], "reason": entry.get("reason"),
                              "model_failure": entry["model_failure"]})
            except AgendaError:
                return None
        identity = (attempt_no, trigger_id, result_hash)
        if identity in seen:
            return None
        seen.add(identity)
        output.append(entry)
    if output != sorted(output, key=lambda value: value["attempt_no"]):
        return None
    return output


def _history_entry(result: dict[str, Any], result_hash: str, item: dict[str, Any], *,
                   attempt_no: int, started_at: str | None, completed_at: str,
                   trigger_id: str | None) -> dict[str, Any] | None:
    try:
        clean = _safe_result(result)
    except AgendaError:
        return None
    if clean != result or type(attempt_no) is not int or not 1 <= attempt_no <= 3:
        return None
    if not isinstance(result_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", result_hash):
        return None
    if trigger_id is not None and not _safe_trigger_id(trigger_id):
        return None
    source = clean.get("source", item.get("url"))
    if source != item.get("url"):
        return None
    if started_at is not None:
        try:
            _now(started_at)
        except AgendaError:
            return None
    try:
        _now(completed_at)
    except AgendaError:
        return None
    entry = {"attempt_no": attempt_no, "trigger_id": trigger_id, "started_at": started_at,
             "completed_at": completed_at, "status": clean["status"],
             "action_kind": item.get("action_kind"), "source": source,
             "source_sha256": clean.get("source_sha256"),
             "question_id": item.get("question_id"), "question_revision": item.get("question_revision"),
             "result_hash": result_hash}
    if clean.get("reason") is not None:
        entry["reason"] = clean["reason"]
    if clean.get("model_failure") is not None:
        entry["model_failure"] = clean["model_failure"]
    entry["summary_hash"] = _history_summary_hash(entry)
    return entry


def _append_attempt_history(raw: str | None, entry: dict[str, Any], item: dict[str, Any]) -> str:
    entries = _decode_attempt_history(raw, item)
    if entries is None:
        entries = []
    identity = (entry["attempt_no"], entry.get("trigger_id"), entry["result_hash"])
    if any((old["attempt_no"], old.get("trigger_id"), old["result_hash"]) == identity for old in entries):
        output = entries
    else:
        output = [*entries, entry]
        output.sort(key=lambda value: value["attempt_no"])
        output = output[-3:]
    return json.dumps(output, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _duplicate_origin_valid(conn: sqlite3.Connection, growth: Any, scope: dict[str, Any], scope_key: str,
                            result: dict[str, Any], *, require_current_revision: bool = False) -> bool:
    event_id = result.get("duplicate_of_event_id")
    candidate_id = result.get("duplicate_of_candidate_id")
    if not event_id and not candidate_id:
        return True
    if not event_id or not candidate_id:
        return False
    candidate = growth.get_candidate(conn, scope, candidate_id, read_only=True)
    metadata = candidate.get("metadata") if isinstance(candidate, dict) else None
    if (candidate is None or not isinstance(metadata, dict)
            or metadata.get("source_event_id") != event_id
            or not isinstance(metadata.get("source_hash"), str)):
        return False
    try:
        growth._validate_source(conn, scope_key, event_id, metadata["source_hash"])
    except Exception:
        return False
    expected_revision = result.get("duplicate_of_revision")
    if expected_revision is not None and (type(expected_revision) is not int
                                          or candidate.get("revision") != expected_revision):
        return False
    return not require_current_revision or (type(expected_revision) is int
                                             and candidate.get("revision") == expected_revision)


def _current_item(conn: sqlite3.Connection, scope: dict[str, Any], scope_key: str,
                  item: dict[str, Any], growth: Any, *,
                  question_index: dict[str, dict[str, Any]] | None = None, _depth: int = 0) -> bool:
    if _depth > 4:
        return False
    if item.get("source_kind") == "question_revisit":
        import companion_question_revisit as revisit
        return revisit.is_current(conn, scope_key, (question_index or {}).get(item.get("question_id")), item)
    if item.get("source_kind") == "question_clue":
        import companion_question_clues as clues
        current = (question_index or {}).get(item.get("question_id"), {})
        if (item.get("action_kind") != "question_clue_review" or item.get("url") not in {"", None}
                or current.get("state") not in {"open", "partial", "put_aside"}
                or current.get("revision") != item.get("question_revision")
                or current.get("question") != item.get("question")):
            return False
        try:
            root = Path(conn.execute("PRAGMA database_list").fetchone()[2]).resolve(strict=True).parents[2]
            return any(item.get("source_id") == "question-clue:" + entry["clue_id"]
                and item.get("source_hash") == entry["clue_hash"]
                for entry in clues.pending_clues(root, scope, item["question_id"], item["question_revision"]))
        except (ValueError, OSError, IndexError):
            return False
    if item.get("question_id") and item.get("source_kind") != "agenda_entity_review":
        root_row = conn.execute("PRAGMA database_list").fetchone()
        if not root_row or not root_row[2]:
            return False
        try:
            root = Path(root_row[2]).resolve(strict=True).parents[2]
        except (OSError, IndexError):
            return False
        if not _question_item_current(question_index or {}, item, root=root, scope=scope):
            return False
    action_kind = item.get("action_kind", "public_read")
    if item.get("source_kind") == "agenda_entity_review":
        qid, qrevision = item.get("question_id"), item.get("question_revision")
        current_question = (question_index or {}).get(qid) if isinstance(qid, str) else None
        match = re.fullmatch(r"agenda_entity_review:([a-f0-9]{32}):(\d+):([a-f0-9]{64}):([a-f0-9]{64}):v1",
                             item.get("source_id") or "")
        if (not QUESTION_ENTITY_SEARCH_RELEASED or item.get("action_kind") != "public_read"
                or not match or match.group(1) != qid or match.group(2) != str(qrevision)
                or not isinstance(current_question, dict)
                or current_question.get("state") not in {"open", "partial"}
                or current_question.get("revision") != qrevision
                or current_question.get("question") != item.get("question")
                or item.get("source_revision") != qrevision
                or item.get("source_hash") != match.group(4)
                or not _https_url(item.get("url"))
                or match.group(3) != hashlib.sha256(item["url"].encode("utf-8")).hexdigest()):
            return False
        parents = conn.execute(f"""SELECT agenda_id,status,result_json,result_hash,source_kind,source_id,source_hash,
            source_revision,candidate_id,revision,question,url,action_kind,seed_source,question_id,question_revision
            FROM {TABLE} WHERE scope_key=? AND question_id=? AND question_revision=? AND url=?
            AND action_kind='public_read' AND status IN ('learned','no_learning')""",
            (scope_key, qid, qrevision, item["url"])).fetchall()
        for row in parents:
            result = _decode_result(row[2], row[3])
            if (not isinstance(result, dict) or result.get("status") != row[1]
                    or result.get("source") != item["url"]
                    or result.get("source_sha256") != match.group(4)
                    or result.get("next_source") is not None
                    or isinstance(result.get("entity_search_strategy"), dict)):
                continue
            parent_item = {"agenda_id": row[0], "source_kind": row[4], "source_id": row[5],
                "source_hash": row[6], "source_revision": row[7], "candidate_id": row[8],
                "revision": row[9], "question": row[10], "url": row[11],
                "action_kind": row[12], "source": row[13], "question_id": row[14],
                "question_revision": row[15]}
            if (_duplicate_origin_valid(conn, growth, scope, scope_key, result,
                                        require_current_revision=True)
                    and _current_item(conn, scope, scope_key, parent_item, growth,
                                      question_index=question_index, _depth=_depth + 1)):
                return True
        return False
    if item.get("source_kind") in {"own_question_search", "own_question_material"}:
        return action_kind == "link_discovery" and bool(_https_url(item.get("url")))
    if item.get("source_kind") == "own_question_lead":
        return action_kind == "public_read" and bool(_https_url(item.get("url")))
    if action_kind == "trial_reconcile":
        if item.get("source_kind") != "chat_local" or item.get("url") not in {None, ""}:
            return False
        checked = _candidate_events(conn, growth, scope, scope_key,
                                    {"candidate_id": item.get("candidate_id"), "revision": item.get("revision")})
        if checked is None:
            return False
        events, candidate = checked
        metadata = candidate.get("metadata") or {}
        return (metadata.get("source_event_id") == item.get("source_id")
                and metadata.get("source_hash") == item.get("source_hash")
                and not any(_public_urls(event) for event in events))
    if item["source_kind"] == "chat_public_url":
        ref = {"candidate_id": item.get("candidate_id"), "revision": item.get("revision")}
        checked = _candidate_events(conn, growth, scope, scope_key, ref)
        if checked is None:
            return False
        events, _candidate = checked
        return any(event.get("event_id") == item.get("source_id")
                   and event.get("source_hash") == item.get("source_hash")
                   and item.get("url") in _public_urls(event) for event in events)
    if item["source_kind"] == "daily_follow_up":
        source_id = item.get("source_id")
        match = re.fullmatch(r"daily_link:([a-f0-9]{64}):([a-f0-9]{64})", source_id or "")
        if not match or match.group(1) != item.get("source_hash"):
            return False
        if match.group(2) != hashlib.sha256(item["url"].encode("utf-8")).hexdigest():
            return False
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "companion_daily_learning" not in tables:
            return False
        rows = conn.execute("SELECT attempts_json FROM companion_daily_learning WHERE scope_key=? "
                            "ORDER BY day DESC LIMIT 60", (scope_key,)).fetchall()
        for (payload,) in rows:
            try:
                attempts = json.loads(payload) if payload else []
            except (TypeError, json.JSONDecodeError):
                continue
            for attempt in attempts if isinstance(attempts, list) else []:
                next_source = attempt.get("next_source") if isinstance(attempt, dict) else None
                if (not isinstance(attempt, dict) or attempt.get("status") not in {"learned", "no_learning"}
                        or attempt.get("source_sha256") != item["source_hash"]
                        or not isinstance(next_source, dict) or next_source.get("source") != source_id
                        or next_source.get("url") != item["url"]):
                    continue
                candidate_id, revision = attempt.get("candidate_id"), attempt.get("revision")
                if item.get("candidate_id") and (candidate_id != item.get("candidate_id")
                                                  or revision != item.get("revision")):
                    continue
                if attempt.get("event_id") and attempt.get("event_hash"):
                    try:
                        growth._validate_source(conn, scope_key, attempt["event_id"], attempt["event_hash"])
                    except Exception:
                        continue
                if item.get("candidate_id"):
                    candidate = growth.get_candidate(conn, scope, item["candidate_id"], read_only=True)
                    if (candidate is None or candidate.get("revision") != item.get("revision")
                            or candidate.get("state") not in {"candidate", "trial", "retained"}
                            or candidate.get("review_required") is True):
                        continue
                return True
        return False
    if item["source_kind"] == "daily_entity_follow_up":
        if (item.get("action_kind") != "link_discovery" or item.get("question_id") is not None
                or not _https_url(item.get("url"))):
            return False
        attempt = _verified_daily_entity_attempt(conn, scope_key, item.get("source_id", ""),
                                                  item["url"], item.get("source_hash", ""),
                                                  item.get("source", ""))
        if (not isinstance(attempt, dict)
                or " ".join(attempt["next_source"]["question"].split())[:MAX_QUESTION] != item.get("question")):
            return False
        candidate_id, revision = attempt.get("candidate_id"), attempt.get("revision")
        if item.get("candidate_id") != candidate_id or item.get("revision") != revision:
            return False
        if candidate_id:
            candidate = growth.get_candidate(conn, scope, candidate_id, read_only=True)
            if (candidate is None or candidate.get("revision") != revision
                    or candidate.get("state") not in {"candidate", "trial", "retained"}
                    or candidate.get("review_required") is True):
                return False
            try:
                growth._validate_source(conn, scope_key, attempt.get("event_id"), attempt.get("event_hash"))
            except Exception:
                return False
        return True
    if item["source_kind"] == "daily_legacy_follow_up":
        prefix = "daily_legacy:"
        value = item.get("source_id") or ""
        if not value.startswith(prefix):
            return False
        day, sep, event_id = value[len(prefix):].partition(":")
        if not sep or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or not event_id:
            return False
        row = conn.execute("""SELECT status,source_sha256,source_url,follow_up_question,event_id,event_hash,
            candidate_id,revision FROM companion_daily_learning WHERE scope_key=? AND day=?""",
            (scope_key, day)).fetchone()
        if (not row or row[0] not in {"learned", "no_learning"} or row[1] != item.get("source_hash")
                or row[2] != item.get("url") or " ".join((row[3] or "").split())[:MAX_QUESTION] != item.get("question")
                or row[4] != event_id or row[6] != item.get("candidate_id") or row[7] != item.get("revision")):
            return False
        try:
            event = growth._validate_source(conn, scope_key, event_id, row[5])
        except Exception:
            return False
        facts = event.get("facts")
        if (event.get("event_kind") != "exploration" or not isinstance(facts, str)
                or f"公开来源：{item['url']}" not in facts
                or f"正文SHA-256：{item['source_hash']}" not in facts):
            return False
        candidate = growth.get_candidate(conn, scope, item.get("candidate_id"), read_only=True)
        metadata = candidate.get("metadata") if isinstance(candidate, dict) else None
        return bool(candidate and candidate.get("revision") == item.get("revision")
                    and candidate.get("state") in {"candidate", "trial", "retained"}
                    and candidate.get("review_required") is False
                    and isinstance(metadata, dict) and metadata.get("source_event_id") == event_id
                    and metadata.get("source_hash") == row[5])
    if item["source_kind"] == "agenda_entity_follow_up":
        match = re.fullmatch(
            r"agenda_entity_search:([a-f0-9]{32}):([a-f0-9]{64}):([a-f0-9]{32}):([a-f0-9]{64})",
            item.get("source_id") or "")
        if (item.get("action_kind") != "link_discovery" or not match
                or not _https_url(item.get("url"))
                or match.group(4) != hashlib.sha256(item["url"].encode("utf-8")).hexdigest()):
            return False
        parent = conn.execute(f"""SELECT status,result_json,result_hash,source_kind,source_id,source_hash,
            source_revision,candidate_id,revision,question,url,action_kind,seed_source,question_id,question_revision
            FROM {TABLE} WHERE scope_key=? AND agenda_id=?""", (scope_key, match.group(1))).fetchone()
        if (not parent or parent[0] not in {"learned", "no_learning"}
                or parent[2] != match.group(2)):
            return False
        result = _decode_result(parent[1], parent[2])
        parent_item = {"agenda_id": match.group(1), "source_kind": parent[3], "source_id": parent[4],
                       "source_hash": parent[5], "source_revision": parent[6], "candidate_id": parent[7],
                       "revision": parent[8], "question": parent[9], "url": parent[10],
                       "action_kind": parent[11], "source": parent[12],
                       "question_id": parent[13], "question_revision": parent[14]}
        next_source = result.get("next_source") if isinstance(result, dict) else None
        proof = next_source.get("proof") if isinstance(next_source, dict) else None
        if (not result or parent[11] != "public_read"
                or not _duplicate_origin_valid(conn, growth, scope, scope_key, result,
                                               require_current_revision=True)
                or not _current_item(conn, scope, scope_key, parent_item, growth,
                                     question_index=question_index, _depth=_depth + 1)
                or not isinstance(next_source, dict)
                or next_source.get("source") != "public-entity-search:" + (
                    proof.get("strategy_id", "") if isinstance(proof, dict) else "")
                or not _valid_entity_search_proof(proof, url=item["url"], parent_url=parent[10],
                                                  parent_hash=result.get("source_sha256"))):
            return False
        strategy_hash = hashlib.sha256(proof["strategy_id"].encode("utf-8")).hexdigest()
        expected_id = f"agenda_entity_search:{match.group(1)}:{parent[2]}:{strategy_hash[:32]}:{match.group(4)}"
        return bool(match.group(3) == strategy_hash[:32] and item.get("source_id") == expected_id
                    and item.get("source_hash") == result.get("source_sha256")
                    and item.get("question") == next_source.get("question")
                    and item.get("question_id") == parent[13]
                    and item.get("question_revision") == parent[14]
                    and item.get("candidate_id") == result.get("candidate_id")
                    and item.get("revision") == result.get("revision"))
    if item["source_kind"] == "agenda_follow_up_discovery":
        match = re.fullmatch(r"agenda_discovery:([a-f0-9]{32}):([a-f0-9]{64}):link-discovery-v[12]",
                             item.get("source_id") or "")
        if (item.get("action_kind") != "link_discovery" or not match
                or not _https_url(item.get("url"))):
            return False
        parent = conn.execute(f"""SELECT status,result_json,result_hash,source_kind,source_id,source_hash,
            source_revision,candidate_id,revision,question,url,action_kind,seed_source,question_id,question_revision
            FROM {TABLE} WHERE scope_key=? AND agenda_id=?""", (scope_key, match.group(1))).fetchone()
        if (not parent or parent[0] not in {"learned", "no_learning"}
                or parent[2] != match.group(2)):
            return False
        result = _decode_result(parent[1], parent[2])
        parent_item = {"agenda_id": match.group(1), "source_kind": parent[3], "source_id": parent[4],
                       "source_hash": parent[5], "source_revision": parent[6], "candidate_id": parent[7],
                       "revision": parent[8], "question": parent[9], "url": parent[10],
                       "action_kind": parent[11], "source": parent[12],
                       "question_id": parent[13], "question_revision": parent[14]}
        if (result is None or result.get("status") != parent[0]
                or not _duplicate_origin_valid(conn, growth, scope, scope_key, result,
                                               require_current_revision=True)
                or not _current_item(conn, scope, scope_key, parent_item, growth,
                                     question_index=question_index, _depth=_depth + 1)):
            return False
        expected_question = _discovery_question(parent_item, result)
        source_revision = parent[8] if type(parent[8]) is int else parent[6]
        return bool(expected_question and result.get("source_sha256") == item.get("source_hash")
                    and expected_question == item.get("question") and parent[10] == item.get("url")
                    and parent[7] == item.get("candidate_id") and parent[8] == item.get("revision")
                    and source_revision == item.get("source_revision"))
    if item["source_kind"] == "agenda_follow_up":
        match = re.fullmatch(r"agenda_link:([a-f0-9]{32}):([a-f0-9]{64}):([a-f0-9]{64})",
                             item.get("source_id") or "")
        if (not match or match.group(2) != item.get("source_hash")
                or match.group(3) != hashlib.sha256(item["url"].encode("utf-8")).hexdigest()):
            return False
        parent = conn.execute(f"""SELECT status,result_json,result_hash,source_kind,source_id,source_hash,
            source_revision,candidate_id,revision,question,url,action_kind,seed_source,question_id,question_revision
            FROM {TABLE} WHERE scope_key=? AND agenda_id=?""", (scope_key, match.group(1))).fetchone()
        if not parent or parent[0] not in {"learned", "no_learning"}:
            return False
        result = _decode_result(parent[1], parent[2])
        parent_item = {"agenda_id": match.group(1), "source_kind": parent[3], "source_id": parent[4],
                       "source_hash": parent[5], "source_revision": parent[6], "candidate_id": parent[7],
                       "revision": parent[8], "question": parent[9], "url": parent[10],
                       "action_kind": parent[11], "source": parent[12],
                       "question_id": parent[13], "question_revision": parent[14]}
        if (result is None or result.get("status") != parent[0]
                or not _duplicate_origin_valid(conn, growth, scope, scope_key, result,
                                               require_current_revision=True)
                or not _current_item(conn, scope, scope_key, parent_item, growth,
                                     question_index=question_index, _depth=_depth + 1)):
            return False
        next_source = result.get("next_source")
        expected_own_source = (f"own-question-link:{hashlib.sha256((item.get('question_id') or '').encode('utf-8')).hexdigest()[:16]}:"
                               f"{item.get('question_revision')}:{match.group(3)}")
        expected_daily_source = f"daily_link:{match.group(2)}:{match.group(3)}"
        source_matches = next_source.get("source") in {expected_daily_source, expected_own_source} \
            if isinstance(next_source, dict) else False
        if (not isinstance(next_source, dict) or next_source.get("url") != item["url"]
                or next_source.get("question") != item.get("question")
                or not source_matches
                or result.get("source_sha256") != item["source_hash"]
                or result.get("candidate_id") != item.get("candidate_id")
                or result.get("revision") != item.get("revision")
                or parent[13] != item.get("question_id") or parent[14] != item.get("question_revision")):
            return False
        if item.get("candidate_id"):
            candidate = growth.get_candidate(conn, scope, item["candidate_id"], read_only=True)
            if (candidate is None or candidate.get("revision") != item.get("revision")
                    or candidate.get("state") not in {"candidate", "trial", "retained"}
                    or candidate.get("review_required") is True):
                return False
            try:
                growth._validate_source(conn, scope_key, result.get("event_id"), result.get("event_hash"))
            except Exception:
                return False
        return True
    return False


def build_question_agenda_item(root: str | Path, scope: dict[str, Any], question_id: str,
                              question_revision: int, *,
                              now: str | datetime | None = None) -> dict[str, Any]:
    """Persist or return the next current agenda item for one exact KEEP question.

    The item is derived only from the existing source-lead/material/topic/search
    policy. Existing active items are returned unchanged; terminal items are
    never reopened and do not prevent a later valid source from being selected.
    """
    if (not isinstance(question_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", question_id)
            or type(question_revision) is not int or question_revision < 1):
        return {"status": "stale", "reason": "question_identity_invalid", "item": None}
    instant = _now(now)
    stamp = _stamp(instant)
    question_index, question_source_status = _own_question_index(root, scope)
    question = question_index.get(question_id)
    if (question_source_status != "ok" or not isinstance(question, dict)
            or question.get("state") not in {"open", "partial"}
            or question.get("revision") != question_revision):
        return {"status": "stale", "reason": "question_not_current", "item": None}

    root_path = Path(root).resolve(strict=True)
    conn, scope_key, _scope_json, _catalog, _learning, growth = _open(
        root_path, scope, write=True, create_table=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Re-read the exact question under the same write transaction that may
        # persist its agenda row. This closes the question-revision race between
        # the initial scope-bound index read and the insert.
        own_store = _load_module("own_questions")
        question_row = conn.execute(f"""SELECT scope_key,question_id,revision,identity_key,question,why_care,
            unknown_json,state,first_occurred_at,registered_at,updated_at,last_progress_at,public_topic,
            public_topic_kind,public_topic_url,sources_json,materials_json,findings_json,agenda_ids_json
            FROM {own_store.QUESTIONS} WHERE scope_key=? AND question_id=?""",
            (scope_key, question_id)).fetchone()
        current_question = own_store._record(question_row) if question_row else None
        if (not isinstance(current_question, dict)
                or current_question.get("state") not in {"open", "partial"}
                or current_question.get("revision") != question_revision):
            conn.execute("ROLLBACK")
            return {"status": "stale", "reason": "question_not_current", "item": None}
        question = current_question
        # The one-question index makes it impossible for this entry point to
        # create agenda rows for sibling questions in the same scope.
        candidates = (_question_sources(root_path, scope, {question_id: question}, MAX_ITEMS,
                                       conn=conn, scope_key=scope_key, growth=growth)
                     if QUESTION_FOLLOW_RELEASED else [])
        had_stale_candidate = False
        for candidate in candidates:
            if (candidate.get("question_id") != question_id
                    or candidate.get("question_revision") != question_revision
                    or not _current_item(conn, scope, scope_key, candidate, growth,
                                         question_index={question_id: question})):
                had_stale_candidate = True
                continue
            row = conn.execute(f"""SELECT agenda_id,source_kind,source_id,source_hash,source_revision,
                candidate_id,revision,question,url,status,attempt_count,lease_until,updated_at,result_json,
                action_kind,last_trigger_id,started_at,question_id,question_revision,last_progress_at,
                attempt_history_json,result_hash FROM {TABLE}
                WHERE scope_key=? AND agenda_id=?""", (scope_key, candidate["agenda_id"])).fetchone()
            inserted = False
            if row is None:
                conn.execute(f"""INSERT OR IGNORE INTO {TABLE}(
                    scope_key,agenda_id,source_kind,action_kind,source_id,source_hash,source_revision,
                    candidate_id,revision,question,url,seed_source,status,created_at,updated_at,
                    question_id,question_revision)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'ready',?,?,?,?)""",
                    (scope_key, candidate["agenda_id"], candidate["source_kind"],
                     candidate.get("action_kind", "public_read"), candidate["source_id"],
                     candidate["source_hash"], candidate["source_revision"], candidate.get("candidate_id"),
                     candidate.get("revision"), candidate["question"], candidate["url"],
                     candidate["seed_source"], stamp, stamp, question_id, question_revision))
                inserted = conn.execute("SELECT changes()").fetchone()[0] == 1
                row = conn.execute(f"""SELECT agenda_id,source_kind,source_id,source_hash,source_revision,
                    candidate_id,revision,question,url,status,attempt_count,lease_until,updated_at,result_json,
                    action_kind,last_trigger_id,started_at,question_id,question_revision,last_progress_at,
                    attempt_history_json,result_hash FROM {TABLE}
                    WHERE scope_key=? AND agenda_id=?""", (scope_key, candidate["agenda_id"])).fetchone()
            if row is None:
                # A conflicting unique seed is not permission to return another
                # row or to mutate it; continue to the next verified strategy.
                had_stale_candidate = True
                continue
            item = _row_item(row, now=stamp)
            if not _current_item(conn, scope, scope_key, item, growth,
                                 question_index={question_id: question}):
                had_stale_candidate = True
                continue
            if item["status"] in {"ready", "retryable", "claimed", "running"}:
                conn.execute("COMMIT")
                return {"status": "ready" if inserted else "existing", "item": item}
            # Preserve terminal history exactly. A different current source
            # strategy may still be offered on a later natural wake.
        conn.execute("COMMIT")
        if had_stale_candidate:
            return {"status": "stale", "reason": "source_not_current", "item": None}
        return {"status": "no_source", "reason": "no_current_question_source", "item": None}
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def build_agenda(root: str | Path, scope: dict[str, Any], *, now: str | datetime | None = None,
                 limit: int = MAX_SEEDS,
                 daily_getter: Callable[[Path, dict[str, Any], str], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Refresh source pointers and return ready items plus daily-compatible seeds."""
    if type(limit) is not int or not 1 <= limit <= MAX_SEEDS:
        raise AgendaError("limit_invalid")
    instant = _now(now)
    stamp = _stamp(instant)
    question_index, question_source_status = _own_question_index(root, scope)
    conn, scope_key, _scope_json, _catalog, _learning, growth = _open(
        root, scope, write=True, create_table=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        candidates = _candidate_sources(conn, scope, scope_key, growth, MAX_ITEMS)
        daily = _daily_sources(conn, Path(root).resolve(strict=True), scope, scope_key,
                               growth, instant, MAX_ITEMS, daily_getter)
        followups = _agenda_followups(conn, scope, scope_key, growth, MAX_ITEMS,
                                      question_index=question_index)
        own_questions = (_question_sources(root, scope, question_index, MAX_ITEMS,
                                           conn=conn, scope_key=scope_key, growth=growth)
                         if QUESTION_FOLLOW_RELEASED else [])
        if not QUESTION_FOLLOW_RELEASED:
            followups = [item for item in followups if not item.get("question_id")]
        clue_reviews = []
        if QUESTION_FOLLOW_RELEASED:
            import companion_question_clues as clues
            for qid, question in question_index.items():
                if question.get("state") not in {"open", "partial", "put_aside"}:
                    continue
                for entry in clues.pending_clues(root, scope, qid, question["revision"]):
                    source_id = "question-clue:" + entry["clue_id"]
                    identity = _item_id("question_clue", source_id, entry["clue_hash"], None,
                        question["revision"], question["question"], "", question_id=qid)
                    clue_reviews.append({"agenda_id": identity, "source_kind": "question_clue",
                        "action_kind": "question_clue_review", "source_id": source_id,
                        "source_hash": entry["clue_hash"], "source_revision": question["revision"],
                        "question": question["question"], "url": "",
                        "seed_source": f"{source_id}:qrev:{question['revision']}",
                        "question_id": qid, "question_revision": question["revision"]})
        proposed = candidates + daily + followups + own_questions + clue_reviews
        for candidate in proposed:
            existing = conn.execute(f"SELECT status FROM {TABLE} WHERE scope_key=? AND agenda_id=?",
                                    (scope_key, candidate["agenda_id"])).fetchone()
            if existing:
                # Finished, active, and expired rows retain their state. Lease recovery
                # happens only in claim_item, after source revalidation.
                continue
            conn.execute(f"""INSERT INTO {TABLE}(
                scope_key,agenda_id,source_kind,action_kind,source_id,source_hash,source_revision,candidate_id,revision,
                question,url,seed_source,status,created_at,updated_at,question_id,question_revision)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'ready',?,?,?,?)""",
                (scope_key, candidate["agenda_id"], candidate["source_kind"], candidate.get("action_kind", "public_read"), candidate["source_id"],
                 candidate["source_hash"], candidate["source_revision"], candidate.get("candidate_id"),
                 candidate.get("revision"), candidate["question"], candidate["url"], candidate["seed_source"],
                 stamp, stamp, candidate.get("question_id"), candidate.get("question_revision")))
        if QUESTION_FOLLOW_RELEASED:
            import companion_question_revisit as revisit
            for question in question_index.values():
                candidate = revisit.candidate(conn, scope_key, question, now=instant)
                if candidate is None:
                    continue
                conn.execute(f"""INSERT OR IGNORE INTO {TABLE}(
                    scope_key,agenda_id,source_kind,action_kind,source_id,source_hash,source_revision,
                    question,url,seed_source,status,created_at,updated_at,question_id,question_revision)
                    VALUES(?,?,?,?,?,?,?,?,?,?,'ready',?,?,?,?)""",
                    (scope_key, candidate["agenda_id"], candidate["source_kind"], candidate["action_kind"],
                     candidate["source_id"], candidate["source_hash"], candidate["source_revision"],
                     candidate["question"], "", candidate["seed_source"], stamp, stamp,
                     candidate["question_id"], candidate["question_revision"]))
        rows = conn.execute(f"""SELECT agenda_id,source_kind,source_id,source_hash,source_revision,candidate_id,revision,
            question,url,seed_source,status,claim_token,last_claim_token,lease_until,attempt_count,result_json,result_hash,
            action_kind,
            created_at,updated_at,question_id,question_revision FROM {TABLE} WHERE scope_key=?""",
            (scope_key,)).fetchall()
        for row in rows:
            item = {"agenda_id": row[0], "source_kind": row[1], "source_id": row[2], "source_hash": row[3],
                    "source_revision": row[4], "candidate_id": row[5], "revision": row[6], "question": row[7],
                    "url": row[8], "source": row[9], "action_kind": row[17], "question_id": row[20],
                    "question_revision": row[21]}
            if row[10] in {"ready", "retryable", "claimed", "running"} and not _current_item(
                    conn, scope, scope_key, item, growth, question_index=question_index):
                conn.execute(f"UPDATE {TABLE} SET status='stale',claim_token=NULL,lease_until=NULL,updated_at=? "
                             "WHERE scope_key=? AND agenda_id=?", (stamp, scope_key, row[0]))
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    items = read_agenda(root, scope, limit=MAX_ITEMS, now=stamp)["items"]
    source_kind_labels = {"chat_public_url": "chat", "daily_follow_up": "daily",
                          "daily_legacy_follow_up": "daily_legacy", "agenda_follow_up": "agenda",
                          "daily_entity_follow_up": "daily_entity_search",
                          "agenda_follow_up_discovery": "agenda_discovery",
                          "agenda_entity_follow_up": "agenda_entity_search",
                          "agenda_entity_review": "agenda_entity_review",
                          "own_question_search": "own_question", "own_question_material": "own_question",
                          "own_question_lead": "own_question_lead"}
    seeds = [{"question": item["question"], "source": _seed_source(
                    item["agenda_id"], source_kind_labels[item["source_kind"]],
                    item["source_hash"], item["source_revision"]), "url": item["url"],
             "action_kind": item["action_kind"],
             **({"question_id": item["question_id"], "question_revision": item["question_revision"]}
                if item.get("question_id") else {}),
             **({"agenda_id": item["agenda_id"]}
                if item["action_kind"] == "link_discovery" else {}),
             **({"parent_source_sha256": item["source_hash"]}
                if item["action_kind"] == "link_discovery" or item["source_kind"] == "agenda_entity_review" else {}),
             **({"source_kind": item["source_kind"]}
                if item["source_kind"] == "agenda_entity_review" else {})}
             for item in items if item["action_kind"] in {"public_read", "link_discovery"}
             and item["status"] in {"ready", "retryable"}][:limit]
    local_review_ready = any(item.get("action_kind") in {"question_clue_review", "question_revisit"}
                             and item.get("status") in {"ready", "retryable"} for item in items)
    return {"status": "ready" if seeds or local_review_ready else "no_source", "items": items,
            "question_source_status": question_source_status,
            "seed_candidates": seeds}


def read_agenda(root: str | Path, scope: dict[str, Any], *, limit: int = MAX_ITEMS,
                now: str | datetime | None = None) -> dict[str, Any]:
    """Read agenda state without creating schema or touching sources/leases."""
    if type(limit) is not int or not 1 <= limit <= MAX_ITEMS:
        raise AgendaError("limit_invalid")
    conn, scope_key, _scope_json, _catalog, _learning, _growth = _open(root, scope, write=False)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
            return {"status": "empty", "items": []}
        items = _read_rows(conn, scope_key, limit=limit, now=now)
        return {"status": "ok" if items else "empty", "items": items}
    finally:
        conn.close()


def record_question_progress(root: str | Path, scope: dict[str, Any], agenda_id: str, *,
                            now: str | datetime | None = None) -> dict[str, Any]:
    """Ask KEEP to derive progress only from this exact persisted agenda result."""
    if not isinstance(agenda_id, str) or not re.fullmatch(r"[a-f0-9]{32}", agenda_id):
        return {"status": "agenda_id_invalid"}
    item = next((entry for entry in read_agenda(root, scope, limit=MAX_ITEMS, now=now).get("items", [])
                 if entry.get("agenda_id") == agenda_id), None)
    if not isinstance(item, dict) or not item.get("question_id"):
        return {"status": "not_question_item"}
    if (item.get("status") not in _TERMINAL or type(item.get("attempt_count")) is not int
            or item["attempt_count"] < 1 or not item.get("started_at") or not item.get("last_result")):
        return {"status": "agenda_result_not_terminal"}
    store = _load_module("own_questions")
    progress = {"revision": item.get("question_revision"), "agenda_id": agenda_id}
    return store.record_progress(root, scope, item["question_id"], progress, now=now)


def offer_question_from_result(root: str | Path, scope: dict[str, Any], agenda_id: str, *,
                               now: str | datetime | None = None) -> dict[str, Any]:
    """Create only the question proposal persisted by this exact finished read."""
    if not QUESTION_FOLLOW_RELEASED:
        return {"status": "release_closed"}
    if not isinstance(agenda_id, str) or not re.fullmatch(r"[a-f0-9]{32}", agenda_id):
        return {"status": "agenda_id_invalid"}
    conn, scope_key, _scope_json, _catalog, _learning, _growth = _open(root, scope, write=False)
    try:
        row = conn.execute(f"""SELECT status,result_json,result_hash,source_kind,source_id,url,action_kind,
            last_trigger_id,started_at,attempt_count FROM {TABLE}
            WHERE scope_key=? AND agenda_id=?""", (scope_key, agenda_id)).fetchone()
        if row is None:
            return {"status": "not_found"}
        status, result_json, result_hash, _source_kind, _source_id, url, action_kind, trigger_id, started_at, attempts = row
        result = _decode_result(result_json, result_hash)
        if result is None:
            return {"status": "result_unverified", "reason": "question_identity_mismatch"}
        try:
            clean = _safe_result(result)
        except AgendaError:
            return {"status": "result_unverified", "reason": "unbound_question_progress"}
        if clean != result:
            return {"status": "result_unverified"}
        if clean.get("question_offer") is None:
            return {"status": "no_question_offer"}
        if (status not in {"learned", "no_learning"} or action_kind != "public_read"
                or not started_at or type(attempts) is not int or attempts < 1
                or not isinstance(trigger_id, str) or not _safe_trigger_id(trigger_id)
                or clean.get("trigger_id") != trigger_id
                or clean.get("source") != url or not _https_url(url)
                or not isinstance(clean.get("source_sha256"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", clean["source_sha256"])):
            return {"status": "result_unverified"}
        offer = clean["question_offer"]
        proposal = {key: offer[key] for key in (
            "question", "why_care", "unknown", "own_interest", "public_topic", "public_topic_kind")}
        proposal["source_refs"] = [
            {"kind": "agenda_result", "agenda_id": agenda_id, "result_hash": result_hash,
             "evidence_role": role}
            for role in ("interest_basis", "question_basis")]
    finally:
        conn.close()
    store = _load_module("own_questions")
    result = store.offer(root, scope, proposal, now=now)
    status = result.get("status") if isinstance(result, dict) else None
    question_id = result.get("question_id") if isinstance(result, dict) else None
    if status not in {"opened", "merged_source", "exists", "closed"}:
        return {"status": "offer_rejected"}
    return {"status": "offered" if status in {"opened", "merged_source"} else status,
            **({"question_id": question_id} if isinstance(question_id, str)
               and re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", question_id) else {}),
            "agenda_id": agenda_id}


def recover_question_offers(root: str | Path, scope: dict[str, Any], *,
                            now: str | datetime | None = None) -> dict[str, Any]:
    """Retry persisted same-result question offers before doing new wake work.

    The offer itself is recovered from the terminal agenda payload and KEEP's
    source verifier. No reader/model call is made and no payload is returned.
    """
    if not QUESTION_FOLLOW_RELEASED:
        return {"status": "release_closed"}
    items = read_agenda(root, scope, limit=MAX_ITEMS, now=now).get("items", [])
    store = _load_module("own_questions")
    existing = store.list_questions(root, scope, limit=MAX_ITEMS)
    known = existing.get("items", []) if isinstance(existing, dict) else []
    for item in items:
        result = item.get("last_result") if isinstance(item, dict) else None
        if (not isinstance(item, dict) or item.get("status") not in {"learned", "no_learning"}
                or item.get("action_kind") != "public_read" or not isinstance(result, dict)
                or not isinstance(result.get("question_offer"), dict)):
            continue
        result_hash = hashlib.sha256(json.dumps(result, ensure_ascii=False, sort_keys=True,
                                                 separators=(",", ":")).encode("utf-8")).hexdigest()
        if any(isinstance(question, dict) and {ref.get("evidence_role") for ref in question.get("sources", [])
                   if isinstance(ref, dict) and ref.get("kind") == "agenda_result"
                   and ref.get("agenda_id") == item.get("agenda_id")
                   and ref.get("result_hash") == result_hash}
               == {"interest_basis", "question_basis"} for question in known):
            continue
        offered = offer_question_from_result(root, scope, item["agenda_id"], now=now)
        status = offered.get("status") if isinstance(offered, dict) else None
        if status in {"offered", "exists", "closed"}:
            return {"status": "recovered", "offer_status": status,
                    "result_status": item["status"],
                    "agenda_id": item["agenda_id"],
                    **({"question_id": offered["question_id"]}
                       if isinstance(offered.get("question_id"), str) else {})}
    return {"status": "none"}


def claim_current(root: str | Path, scope: dict[str, Any], agenda_id: str, claim_token: str, *,
                  now: str | datetime | None = None) -> bool:
    """Read-only lease/source guard for bounded work between reader and writeback.

    Returns true only while this exact token still owns a claimed/running item,
    its lease is live, and its original source/revision remains current.
    It never creates schema, changes item state, or returns the token.
    """
    if (not isinstance(agenda_id, str) or not re.fullmatch(r"[a-f0-9]{32}", agenda_id)
            or not isinstance(claim_token, str) or not re.fullmatch(r"[a-f0-9]{32}", claim_token)):
        return False
    instant = _now(now)
    question_index, _question_status = _own_question_index(root, scope)
    conn, scope_key, _scope_json, _catalog, _learning, growth = _open(root, scope, write=False)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
            return False
        row = conn.execute(f"""SELECT source_kind,source_id,source_hash,source_revision,candidate_id,revision,
            question,url,status,claim_token,lease_until,action_kind,seed_source,question_id,question_revision
            FROM {TABLE} WHERE scope_key=? AND agenda_id=?""", (scope_key, agenda_id)).fetchone()
        if row is None or row[8] not in {"claimed", "running"} or row[9] != claim_token:
            return False
        try:
            if not row[10] or _now(row[10]) <= instant:
                return False
        except AgendaError:
            return False
        item = {"agenda_id": agenda_id, "source_kind": row[0], "source_id": row[1],
                "source_hash": row[2], "source_revision": row[3], "candidate_id": row[4],
                "revision": row[5], "question": row[6], "url": row[7],
                "action_kind": row[11], "source": row[12], "question_id": row[13],
                "question_revision": row[14]}
        return _current_item(conn, scope, scope_key, item, growth, question_index=question_index)
    finally:
        conn.close()


def interrupt_trigger(root: str | Path, scope: dict[str, Any], trigger_id: str, reason: str, *,
                      now: str | datetime | None = None) -> dict[str, Any]:
    """Close an unfinished child execution by its persisted wake trigger only.

    The failure receipt is lifecycle evidence, not a learning outcome. A late
    callback cannot update a completed item or a row claimed by another trigger.
    """
    if not _safe_trigger_id(trigger_id):
        raise AgendaError("trigger_id_invalid")
    if reason not in _INTERRUPT_REASONS:
        raise AgendaError("interrupt_reason_invalid")
    stamp = _stamp(now)
    conn, scope_key, _scope_json, _catalog, _learning, _growth = _open(root, scope, write=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(f"""SELECT agenda_id,status,claim_token,last_trigger_id,attempt_count,started_at,
            source_id,source_hash,source_revision,candidate_id,revision
            FROM {TABLE} WHERE scope_key=? AND last_trigger_id=? AND status IN ('claimed','running')
            ORDER BY updated_at DESC""", (scope_key, trigger_id)).fetchall()
        if not rows:
            conn.execute("ROLLBACK")
            return {"status": "not_active", "affected": False}
        affected = []
        for row in rows:
            agenda_id, _status, token, saved_trigger = row[:4]
            if not token or saved_trigger != trigger_id:
                continue
            receipt = {"status": "failed", "reason": reason, "trigger_id": trigger_id}
            encoded = json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            result_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            cursor = conn.execute(f"""UPDATE {TABLE} SET status='retryable',claim_token=NULL,last_claim_token=?,
                lease_until=NULL,result_json=?,result_hash=?,updated_at=?
                WHERE scope_key=? AND agenda_id=? AND status IN ('claimed','running')
                  AND claim_token=? AND last_trigger_id=?""",
                (token, encoded, result_hash, stamp, scope_key, agenda_id, token, trigger_id))
            if cursor.rowcount == 1:
                affected.append(row)
        if not affected:
            conn.execute("ROLLBACK")
            return {"status": "not_active", "affected": False}
        conn.execute("COMMIT")
        return {"status": "interrupted", "affected": True, "affected_count": len(affected),
                "agenda_ids": [row[0] for row in affected], "reason": reason,
                "attempts": [{"agenda_id": row[0], "attempt_count": row[4], "started_at": row[5]}
                             for row in affected]}
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def claim_item(root: str | Path, scope: dict[str, Any], agenda_id: str, *,
               now: str | datetime | None = None, lease_seconds: int = 900,
               trigger_id: str | None = None) -> dict[str, Any]:
    """Claim one current agenda item with a compare-and-swap lease."""
    if not isinstance(agenda_id, str) or not re.fullmatch(r"[a-f0-9]{32}", agenda_id):
        raise AgendaError("agenda_id_invalid")
    if type(lease_seconds) is not int or not 1 <= lease_seconds <= LEASE_SECONDS_MAX:
        raise AgendaError("lease_invalid")
    if trigger_id is not None and not _safe_trigger_id(trigger_id):
        raise AgendaError("trigger_id_invalid")
    instant = _now(now)
    stamp = _stamp(instant)
    until = _stamp(instant + timedelta(seconds=lease_seconds))
    question_index, _question_status = _own_question_index(root, scope)
    conn, scope_key, _scope_json, _catalog, _learning, growth = _open(
        root, scope, write=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(f"""SELECT agenda_id,source_kind,source_id,source_hash,source_revision,candidate_id,
            revision,question,url,status,claim_token,last_claim_token,lease_until,attempt_count,result_json,result_hash,
            action_kind,seed_source,question_id,question_revision,started_at,updated_at,attempt_history_json,last_trigger_id
            FROM {TABLE} WHERE scope_key=? AND agenda_id=?""", (scope_key, agenda_id)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return {"status": "not_found"}
        item = {"agenda_id": row[0], "source_kind": row[1], "source_id": row[2], "source_hash": row[3],
                "source_revision": row[4], "candidate_id": row[5], "revision": row[6], "question": row[7],
                "url": row[8], "action_kind": row[16], "source": row[17],
                "question_id": row[18], "question_revision": row[19]}
        question = question_index.get(item.get("question_id")) if item.get("question_id") else None
        topic = validate_public_topic(question.get("public_topic"), question.get("public_topic_kind")) \
            if isinstance(question, dict) else None
        if topic:
            item["public_topic_kind"], item["public_topic"] = topic
        if row[9] in _TERMINAL:
            full = conn.execute(f"""SELECT agenda_id,source_kind,source_id,source_hash,source_revision,candidate_id,
                revision,question,url,status,attempt_count,lease_until,updated_at,result_json,action_kind,last_trigger_id,
                started_at,question_id,question_revision,last_progress_at
                FROM {TABLE} WHERE scope_key=? AND agenda_id=?""", (scope_key, agenda_id)).fetchone()
            conn.execute("COMMIT")
            return {"status": "already_finished", "item": _row_item(full, now=now)}
        if not _current_item(conn, scope, scope_key, item, growth, question_index=question_index):
            conn.execute(f"UPDATE {TABLE} SET status='stale',claim_token=NULL,lease_until=NULL,updated_at=? "
                         "WHERE scope_key=? AND agenda_id=?", (stamp, scope_key, agenda_id))
            conn.execute("COMMIT")
            return {"status": "stale", "agenda_id": agenda_id}
        if row[9] in {"claimed", "running"} and row[12]:
            try:
                active = _now(row[12]) > instant
            except AgendaError:
                active = False
            if active:
                conn.execute("COMMIT")
                return {"status": "busy", "agenda_id": agenda_id, "lease_until": row[12]}
        if row[9] == "exhausted" or row[13] >= 3:
            conn.execute(f"UPDATE {TABLE} SET status='exhausted',claim_token=NULL,lease_until=NULL,updated_at=? "
                         "WHERE scope_key=? AND agenda_id=?", (stamp, scope_key, agenda_id))
            conn.execute("COMMIT")
            return {"status": "exhausted", "agenda_id": agenda_id}
        history_json = row[22]
        if row[9] == "retryable":
            previous = _decode_result(row[14], row[15])
            if isinstance(previous, dict) and previous.get("status") == "failed":
                prior_item = {**item, "action_kind": row[16], "question_id": row[18],
                              "question_revision": row[19]}
                prior_entry = _history_entry(previous, row[15], prior_item,
                    attempt_no=row[13], started_at=row[20], completed_at=row[21] or stamp,
                    trigger_id=row[23])
                if prior_entry is not None:
                    history_json = _append_attempt_history(history_json, prior_entry, prior_item)
        reflection_checkpoint = _decode_reflection_checkpoint(
            row[14], row[15], agenda_id=agenda_id, requested_url=item["url"],
            question=item["question"], seed_source=row[17],
            action_kind=item["action_kind"], question_id=item.get("question_id"),
            question_revision=item.get("question_revision"))
        token = uuid4().hex
        cursor = conn.execute(f"""UPDATE {TABLE} SET status='claimed',claim_token=?,lease_until=?,
            last_trigger_id=?,attempt_history_json=?,attempt_count=attempt_count+1,updated_at=?
            WHERE scope_key=? AND agenda_id=? AND status IN ('ready','retryable','claimed','running')
            AND (lease_until IS NULL OR lease_until<=?)""",
            (token, until, trigger_id, history_json, stamp, scope_key, agenda_id, stamp))
        if cursor.rowcount != 1:
            conn.execute("ROLLBACK")
            return {"status": "busy", "agenda_id": agenda_id}
        conn.execute("COMMIT")
        return {"status": "claimed", "agenda_id": agenda_id, "item_id": agenda_id,
                "claim_token": token, "lease_until": until,
                "item": {**item, "item_id": agenda_id, "claim_token": token, "lease_until": until,
                         "trigger_id": trigger_id,
                         **({"question_id": item["question_id"],
                             "question_revision": item["question_revision"]}
                            if item.get("question_id") else {}),
                         **({"parent_source_sha256": item["source_hash"]}
                            if item["action_kind"] == "link_discovery"
                               or item["source_kind"] == "agenda_entity_review" else {}),
                         **({"reflection_checkpoint": reflection_checkpoint}
                            if reflection_checkpoint else {})}}
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def mark_started(root: str | Path, scope: dict[str, Any], agenda_id: str, claim_token: str, *,
                 now: str | datetime | None = None) -> dict[str, Any]:
    """Record that the caller has reached the actual reader boundary."""
    stamp = _stamp(now)
    question_index, _question_status = _own_question_index(root, scope)
    conn, scope_key, _scope_json, _catalog, _learning, growth = _open(root, scope, write=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(f"SELECT source_kind,source_id,source_hash,source_revision,candidate_id,revision,question,url,status,claim_token,lease_until,action_kind,question_id,question_revision,seed_source "
                           f"FROM {TABLE} WHERE scope_key=? AND agenda_id=?", (scope_key, agenda_id)).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            return {"status": "not_found"}
        item = {"agenda_id": agenda_id, "source_kind": row[0], "source_id": row[1], "source_hash": row[2],
                "source_revision": row[3], "candidate_id": row[4], "revision": row[5], "question": row[6],
                "url": row[7], "source": row[14], "action_kind": row[11], "question_id": row[12],
                "question_revision": row[13]}
        if row[8] != "claimed" or row[9] != claim_token or (row[10] and _now(row[10]) <= _now(now)):
            conn.execute("ROLLBACK")
            return {"status": "lease_lost"}
        if not _current_item(conn, scope, scope_key, item, growth, question_index=question_index):
            conn.execute(f"UPDATE {TABLE} SET status='stale',claim_token=NULL,lease_until=NULL,updated_at=? "
                         "WHERE scope_key=? AND agenda_id=? AND claim_token=?",
                         (stamp, scope_key, agenda_id, claim_token))
            conn.execute("COMMIT")
            return {"status": "stale"}
        conn.execute(f"UPDATE {TABLE} SET status='running',started_at=?,updated_at=? "
                     f"WHERE scope_key=? AND agenda_id=? AND claim_token=?",
                     (stamp, stamp, scope_key, agenda_id, claim_token))
        conn.execute("COMMIT")
        return {"status": "started", "agenda_id": agenda_id}
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _decode_reflection_checkpoint(result_json: str | None, result_hash: str | None, *,
                                  agenda_id: str, requested_url: str, question: str, seed_source: str,
                                  action_kind: str,
                                  question_id: str | None, question_revision: int | None) -> dict[str, Any] | None:
    try:
        envelope = json.loads(result_json) if result_json else None
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(envelope, dict) or envelope.get("_reading_reflection_checkpoint") != 1:
        return None
    encoded = json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if not isinstance(result_hash, str) or hashlib.sha256(encoded.encode("utf-8")).hexdigest() != result_hash:
        return None
    checkpoint = envelope.get("checkpoint")
    if not isinstance(checkpoint, dict):
        return None
    import companion_reading_self as reading_self
    clean = reading_self.validate_reflection_checkpoint(checkpoint, attempt_id=agenda_id,
        requested_url=requested_url, question=checkpoint.get("question"), item_question=question,
        seed_source=seed_source,
        question_id=question_id, question_revision=question_revision, action_kind=action_kind)
    if clean is None or clean.get("action_kind") != "public_read":
        return None
    if envelope.get("question_id") != question_id or envelope.get("question_revision") != question_revision:
        return None
    return clean


def save_reflection_checkpoint(root: str | Path, scope: dict[str, Any], agenda_id: str,
                               claim_token: str, checkpoint: dict[str, Any], *,
                               now: str | datetime | None = None) -> dict[str, Any]:
    """Durably stage this exact public-read model result while retaining the original lease."""
    stamp = _stamp(now)
    conn, scope_key, _scope_json, _catalog, _learning, _growth = _open(root, scope, write=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(f"SELECT status,claim_token,lease_until,url,action_kind,question_id,question_revision,"
            f"last_trigger_id,question,seed_source FROM {TABLE} WHERE scope_key=? AND agenda_id=?",
            (scope_key, agenda_id)).fetchone()
        if not row or row[0] != "running" or row[1] != claim_token:
            conn.execute("ROLLBACK")
            return {"status": "lease_lost"}
        try:
            if not row[2] or _now(row[2]) <= _now(now):
                conn.execute("ROLLBACK")
                return {"status": "lease_lost"}
        except AgendaError:
            conn.execute("ROLLBACK")
            return {"status": "lease_lost"}
        import companion_reading_self as reading_self
        clean = reading_self.validate_reflection_checkpoint(checkpoint, attempt_id=agenda_id,
            requested_url=row[3], question=checkpoint.get("question"), item_question=row[8], seed_source=row[9],
            question_id=row[5], question_revision=row[6], action_kind=row[4])
        if clean is None or clean.get("action_kind") != "public_read":
            conn.execute("ROLLBACK")
            return {"status": "checkpoint_invalid"}
        envelope = {"_reading_reflection_checkpoint": 1, "checkpoint": clean,
                    "question_id": row[5], "question_revision": row[6], "trigger_id": row[7]}
        encoded = json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        conn.execute(f"UPDATE {TABLE} SET result_json=?,result_hash=?,updated_at=? WHERE scope_key=? "
            "AND agenda_id=? AND status='running' AND claim_token=?",
            (encoded, digest, stamp, scope_key, agenda_id, claim_token))
        conn.execute("COMMIT")
        return {"status": "saved", "result_hash": digest}
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _local_snapshot(candidate_row: tuple[Any, ...], growth: Any) -> dict[str, Any]:
    candidate = growth._revision_snapshot(candidate_row)
    applicability = candidate.get("applicability", {})
    digest = hashlib.sha256(json.dumps(applicability, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":")).encode("utf-8")).hexdigest()
    return {"candidate_id": candidate["candidate_id"], "revision": candidate["revision"],
            "state": candidate["state"], "review_required": candidate["review_required"],
            "use_count": candidate["use_count"], "trial_started_at": candidate["trial_started_at"],
            "trial_deadline": candidate["trial_deadline"], "applicability_sha256": digest}


def execute_local_item(root: str | Path, scope: dict[str, Any], claimed_item: dict[str, Any], *,
                       now: str | datetime | None = None) -> dict[str, Any]:
    """Run the bounded local trial reconciliation and atomically save its receipt.

    This performs no model, reader, network, or QQ action. Expired trials follow
    the existing ``weekly_curate`` transition exactly; all other current states
    produce an auditable no-work result.
    """
    if not isinstance(claimed_item, dict):
        raise AgendaError("item_invalid")
    agenda_id = claimed_item.get("agenda_id") or claimed_item.get("item_id")
    claim_token = claimed_item.get("claim_token")
    if (not isinstance(agenda_id, str) or not re.fullmatch(r"[a-f0-9]{32}", agenda_id)
            or not isinstance(claim_token, str) or not re.fullmatch(r"[a-f0-9]{32}", claim_token)
            or claimed_item.get("action_kind") != "trial_reconcile"):
        raise AgendaError("local_item_invalid")
    instant = _now(now)
    stamp = _stamp(instant)
    conn, scope_key, _scope_json, _catalog, _learning, growth = _open(root, scope, write=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(f"""SELECT status,claim_token,last_claim_token,result_hash,source_kind,source_id,
            source_hash,source_revision,candidate_id,revision,question,url,lease_until,started_at,action_kind,last_trigger_id
            FROM {TABLE} WHERE scope_key=? AND agenda_id=?""", (scope_key, agenda_id)).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            return {"status": "not_found", "agenda_id": agenda_id}
        if row[2] == claim_token and row[3]:
            previous = conn.execute(f"SELECT result_json FROM {TABLE} WHERE scope_key=? AND agenda_id=?",
                                     (scope_key, agenda_id)).fetchone()
            conn.execute("COMMIT")
            try:
                return {**json.loads(previous[0]), "agenda_id": agenda_id, "idempotent": True}
            except (TypeError, json.JSONDecodeError):
                return {"status": row[0], "agenda_id": agenda_id, "idempotent": True}
        if row[14] != "trial_reconcile" or row[0] not in {"claimed", "running"} or row[1] != claim_token:
            conn.execute("ROLLBACK")
            return {"status": "lease_lost", "agenda_id": agenda_id}
        if row[12] and _now(row[12]) <= instant:
            conn.execute("ROLLBACK")
            return {"status": "lease_lost", "agenda_id": agenda_id}
        item = {"agenda_id": agenda_id, "source_kind": row[4], "source_id": row[5],
                "source_hash": row[6], "source_revision": row[7], "candidate_id": row[8],
                "revision": row[9], "question": row[10], "url": row[11], "action_kind": row[14]}
        if not _current_item(conn, scope, scope_key, item, growth):
            conn.execute(f"UPDATE {TABLE} SET status='stale',claim_token=NULL,lease_until=NULL,updated_at=? "
                         "WHERE scope_key=? AND agenda_id=? AND claim_token=?",
                         (stamp, scope_key, agenda_id, claim_token))
            conn.execute("COMMIT")
            return {"status": "stale", "agenda_id": agenda_id}
        conn.execute(f"UPDATE {TABLE} SET status='running',started_at=COALESCE(started_at,?),updated_at=? "
                     "WHERE scope_key=? AND agenda_id=? AND claim_token=?",
                     (stamp, stamp, scope_key, agenda_id, claim_token))
        candidate_row = growth._read_candidate(conn, scope_key, row[8])
        if candidate_row is None or candidate_row[1] != row[9]:
            conn.execute("ROLLBACK")
            return {"status": "stale", "agenda_id": agenda_id}
        before = _local_snapshot(candidate_row, growth)
        reason = "candidate_not_trial"
        should_reconcile = False
        if before["state"] == "trial" and not before["review_required"]:
            if before["use_count"] >= growth.TRIAL_USES:
                reason, should_reconcile = "trial_use_limit_reached", True
            elif before["trial_started_at"]:
                started = growth._now(before["trial_started_at"])
                if instant >= started + timedelta(days=growth.TRIAL_DAYS):
                    reason, should_reconcile = "trial_window_ended", True
                else:
                    reason = "trial_not_expired"
            else:
                reason = "trial_not_expired"
        after = before
        if should_reconcile:
            new_revision = before["revision"] + 1
            conn.execute("""UPDATE growth_candidates SET state='candidate',review_required=1,revision=?,updated_at=?
                WHERE scope_key=? AND candidate_id=? AND revision=? AND state='trial' AND review_required=0""",
                (new_revision, stamp, scope_key, row[8], before["revision"]))
            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                conn.execute("ROLLBACK")
                return {"status": "stale", "agenda_id": agenda_id}
            updated_row = growth._read_candidate(conn, scope_key, row[8])
            after = _local_snapshot(updated_row, growth)
            conn.execute("INSERT INTO growth_revisions VALUES(?,?,?,?,?,?,?)",
                (scope_key, row[8], new_revision, "trial_complete_review", "system",
                 growth._json(growth._revision_snapshot(updated_row)), stamp))
        local_result = {"action": "trial_reconcile", "reason": reason,
                        "changed": should_reconcile, "before": before, "after": after}
        clean = _safe_result({"status": "updated" if should_reconcile else "no_work",
                              "local_result": local_result,
                              **({"trigger_id": row[15]} if row[15] else {})})
        encoded = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        result_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        final_status = clean["status"]
        cursor = conn.execute(f"""UPDATE {TABLE} SET status=?,claim_token=NULL,last_claim_token=?,lease_until=NULL,
            result_json=?,result_hash=?,updated_at=? WHERE scope_key=? AND agenda_id=? AND claim_token=?""",
            (final_status, claim_token, encoded, result_hash, stamp, scope_key, agenda_id, claim_token))
        if cursor.rowcount != 1:
            conn.execute("ROLLBACK")
            return {"status": "lease_lost", "agenda_id": agenda_id}
        conn.execute("COMMIT")
        return {**clean, "agenda_id": agenda_id, "idempotent": False}
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _safe_result(result: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(result, dict) or result.get("status") not in {
            "learned", "no_learning", "source_unreadable", "failed", "updated", "no_work"}:
        raise AgendaError("result_invalid")
    allowed = {"status", "reason", "source", "source_sha256", "event_id", "event_hash", "candidate_id", "revision",
               "candidate_state", "next_source", "next_source_error", "local_result", "trigger_id",
               "duplicate_of_event_id", "duplicate_of_candidate_id", "duplicate_of_revision",
               "follow_up_question", "parent_source_sha256", "novelty", "question_id",
               "question_revision", "question_progress", "question_finding", "question_quote",
               "remaining_unknown", "question_disposition_reason", "discovery_status",
               "question_offer", "brain_decision_summary", "entity_search_strategy",
               "model_failure", "question_clue_decisions", "question_revisit", "question_reconsideration",
               "reading_self"}
    clean = {key: result[key] for key in allowed if key in result and result[key] is not None}
    if "question_reconsideration" in clean:
        choice = clean["question_reconsideration"]
        if (not isinstance(choice, dict) or set(choice) != {"choice", "reason", "brain_choice"}
                or not isinstance(choice.get("choice"), str) or choice["choice"] not in {"resume", "keep_put_aside"}
                or not isinstance(choice.get("reason"), str) or not 1 <= len(choice["reason"].strip()) <= 240
                or choice.get("brain_choice") != ("continue_learning" if choice["choice"] == "resume" else "stop_learning")
                or clean.get("status") != "no_learning" or not clean.get("question_id")):
            raise AgendaError("question_reconsideration_invalid")
    if "question_revisit" in clean:
        import companion_question_revisit as revisit
        revisit.validate_revisit(clean["question_revisit"])
        if clean.get("status") != "no_learning" or not clean.get("question_id"):
            raise AgendaError("question_revisit_invalid")
    if "reading_self" in clean:
        try:
            import companion_reading_self as reading_self
            clean["reading_self"] = reading_self.validate_result(clean["reading_self"])
        except (ValueError, TypeError) as exc:
            raise AgendaError("reading_self_result_invalid") from exc
    if "question_clue_decisions" in clean:
        choices = clean["question_clue_decisions"]
        if (not isinstance(choices, list) or len(choices) > 10
                or any(not isinstance(item, dict) or set(item) != {"clue_id", "clue_hash", "outcome", "reason"}
                    or not isinstance(item.get("clue_id"), str) or not re.fullmatch(r"[a-f0-9]{32}", item["clue_id"])
                    or not isinstance(item.get("clue_hash"), str) or not re.fullmatch(r"[a-f0-9]{64}", item["clue_hash"])
                    or not isinstance(item.get("outcome"), str) or item["outcome"] not in {"adopted", "deferred"}
                    or not isinstance(item.get("reason"), str) or not 1 <= len(item["reason"].strip()) <= 240
                    for item in choices)
                or len({item["clue_id"] for item in choices}) != len(choices)
                or not clean.get("question_id") or clean.get("status") not in {"learned", "no_learning"}):
            raise AgendaError("clue_decision_invalid")
    for key in ("reason", "source_sha256", "event_id", "event_hash", "candidate_id", "candidate_state", "next_source_error"):
        if key in clean and (not isinstance(clean[key], str) or len(clean[key]) > 256):
            raise AgendaError("result_invalid")
    if "trigger_id" in clean and not _safe_trigger_id(clean["trigger_id"]):
        raise AgendaError("result_invalid")
    if "source_sha256" in clean and not re.fullmatch(r"[a-f0-9]{64}", clean["source_sha256"]):
        raise AgendaError("result_invalid")
    if "source" in clean and (not isinstance(clean["source"], str) or not _https_url(clean["source"])):
        raise AgendaError("result_invalid")
    model_failure = clean.get("model_failure")
    if model_failure is not None:
        if (clean.get("status") != "failed" or clean.get("reason") != "model_execution_failed"
                or not isinstance(model_failure, dict)
                or not {"category"}.issubset(model_failure)
                or not set(model_failure).issubset({"category", "phase", "agent_run_id"})
                or not isinstance(model_failure.get("category"), str)
                or model_failure.get("category") not in SAFE_FAILURE_CATEGORIES
                or ("phase" in model_failure and
                    (not isinstance(model_failure["phase"], str)
                     or model_failure["phase"] not in SAFE_FAILURE_PHASES))
                or ("agent_run_id" in model_failure and
                    (not isinstance(model_failure["agent_run_id"], str)
                     or not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                                         model_failure["agent_run_id"])
                     or str(UUID(model_failure["agent_run_id"])) != model_failure["agent_run_id"]))):
            raise AgendaError("result_invalid")
    question_offer = clean.get("question_offer")
    brain_summary = clean.get("brain_decision_summary")
    if question_offer is not None:
        offer_fields = {"question", "why_care", "unknown", "own_interest", "public_topic",
                        "public_topic_kind", "interest_basis_quote", "question_basis_quote"}
        if (not isinstance(question_offer, dict) or set(question_offer) != offer_fields
                or any(not isinstance(question_offer.get(key), str) or not question_offer[key].strip()
                       or len(question_offer[key]) > max_len for key, max_len in (
                           ("question", MAX_QUESTION), ("why_care", 240), ("unknown", 500),
                           ("interest_basis_quote", 160), ("question_basis_quote", MAX_QUOTE)))
                or question_offer.get("own_interest") is not True
                or question_offer.get("public_topic") is not None and not isinstance(question_offer.get("public_topic"), str)
                or question_offer.get("public_topic_kind") is not None and question_offer.get("public_topic_kind") not in _PUBLIC_TOPIC_INDEX
                or (question_offer.get("public_topic") is None) != (question_offer.get("public_topic_kind") is None)
                or not isinstance(brain_summary, dict) or set(brain_summary) != {"attention", "stance"}
                or any(not isinstance(brain_summary.get(key), str) or len(brain_summary[key]) > 160
                       for key in ("attention", "stance"))
                or question_offer["question"] != clean.get("follow_up_question")
                or question_offer["question_basis_quote"] not in question_offer["question"]
                or not any(question_offer["interest_basis_quote"] in brain_summary[key]
                           for key in ("attention", "stance"))):
            raise AgendaError("result_invalid")
    elif brain_summary is not None:
        raise AgendaError("result_invalid")
    if "parent_source_sha256" in clean and not re.fullmatch(r"[a-f0-9]{64}", clean["parent_source_sha256"]):
        raise AgendaError("result_invalid")
    if "follow_up_question" in clean and (not isinstance(clean["follow_up_question"], str)
                                          or not clean["follow_up_question"].strip()
                                          or len(clean["follow_up_question"]) > MAX_QUESTION):
        raise AgendaError("result_invalid")
    novelty = clean.get("novelty")
    if novelty is not None:
        prior_ids = novelty.get("compared_prior_ids") if isinstance(novelty, dict) else None
        if (not isinstance(novelty, dict)
                or set(novelty) != {"kind", "compared_prior_ids", "delta", "supporting_quote"}
                or not isinstance(novelty.get("kind"), str)
                or novelty.get("kind") not in {"review", "new", "uncertain"}
                or not isinstance(prior_ids, list) or not 1 <= len(prior_ids) <= 12
                or any(not isinstance(value, str) or not value or len(value) > 240 for value in prior_ids)
                or len(set(prior_ids)) != len(prior_ids)
                or not isinstance(novelty.get("delta"), str) or len(novelty["delta"]) > 500
                or not isinstance(novelty.get("supporting_quote"), str)
                or len(novelty["supporting_quote"]) > 600):
            raise AgendaError("result_invalid")
    duplicate_fields = {"duplicate_of_event_id", "duplicate_of_candidate_id"}
    if (duplicate_fields.intersection(clean)
            and not duplicate_fields.issubset(clean)):
        raise AgendaError("result_invalid")
    for key in duplicate_fields:
        if key in clean and (not isinstance(clean[key], str) or not clean[key] or len(clean[key]) > 200):
            raise AgendaError("result_invalid")
    if "duplicate_of_revision" in clean and (type(clean["duplicate_of_revision"]) is not int
                                                or clean["duplicate_of_revision"] < 1):
        raise AgendaError("result_invalid")
    qid, qrevision = clean.get("question_id"), clean.get("question_revision")
    qfields = ("question_progress", "question_finding", "question_quote", "remaining_unknown",
               "question_disposition_reason")
    if (qid is not None and (not isinstance(qid, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", qid)
                             or type(qrevision) is not int or qrevision < 1)
            or qid is None and qrevision is not None):
        raise AgendaError("result_invalid")
    if qid is None and any(key in clean for key in qfields):
        raise AgendaError("result_invalid")
    progress = clean.get("question_progress")
    if progress is not None and progress not in {"open", "partial", "answered", "put_aside"}:
        raise AgendaError("result_invalid")
    for key, limit in (("question_finding", 600), ("question_quote", 600),
                       ("remaining_unknown", 600), ("question_disposition_reason", 300)):
        if key in clean and (not isinstance(clean[key], str) or not clean[key].strip() or len(clean[key]) > limit):
            raise AgendaError("result_invalid")
    if progress == "open" and any(clean.get(key) is not None for key in
            ("question_finding", "question_quote", "question_disposition_reason")):
        raise AgendaError("result_invalid")
    if progress == "partial" and not all(clean.get(key) for key in qfields[1:4]):
        raise AgendaError("result_invalid")
    if progress == "answered" and (not clean.get("question_finding") or not clean.get("question_quote")
                                    or clean.get("remaining_unknown")):
        raise AgendaError("result_invalid")
    if progress == "put_aside" and (not clean.get("question_disposition_reason")
                                     or any(clean.get(key) for key in qfields[1:4])):
        raise AgendaError("result_invalid")
    if progress is None and any(key in clean for key in qfields[1:]):
        raise AgendaError("result_invalid")
    if "discovery_status" in clean and clean["discovery_status"] not in {"links_found", "no_public_source"}:
        raise AgendaError("result_invalid")
    for key in ("revision",):
        if key in clean and (type(clean[key]) is not int or clean[key] < 1):
            raise AgendaError("result_invalid")
    next_source = clean.get("next_source")
    if next_source is not None:
        if (not isinstance(next_source, dict) or set(next_source) not in (
                    {"question", "source", "url"}, {"question", "source", "url", "proof"})
                or not isinstance(next_source.get("question"), str) or len(next_source["question"]) > MAX_QUESTION
                or not isinstance(next_source.get("source"), str) or len(next_source["source"]) > 200
                or not _https_url(next_source.get("url"))):
            raise AgendaError("result_invalid")
        if "proof" in next_source:
            proof = next_source["proof"]
            if (not isinstance(proof, dict) or set(proof) != {"status", "kind", "strategy", "strategy_id", "query",
                    "url", "search_endpoint", "source_url", "source_sha256", "evidence_kind"}
                    or any(not isinstance(proof.get(key), str) for key in proof)):
                raise AgendaError("result_invalid")
    strategy_result = clean.get("entity_search_strategy")
    if strategy_result is not None:
        if (not isinstance(strategy_result, dict)
                or set(strategy_result) != {"version", "source_sha256", "outcome"}
                or strategy_result.get("version") != "v1"
                or not isinstance(strategy_result.get("source_sha256"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", strategy_result["source_sha256"])
                or strategy_result.get("source_sha256") != clean.get("source_sha256")
                or strategy_result.get("outcome") not in {"candidate_validated", "reader_link_selected", "no_candidate"}):
            raise AgendaError("result_invalid")
    if clean["status"] in {"updated", "no_work"}:
        local = clean.get("local_result")
        fields = {"action", "reason", "changed", "before", "after"}
        snapshot_fields = {"candidate_id", "revision", "state", "review_required", "use_count",
                           "trial_started_at", "trial_deadline", "applicability_sha256"}
        if (not isinstance(local, dict) or set(local) != fields or local.get("action") != "trial_reconcile"
                or local.get("reason") not in {"trial_use_limit_reached", "trial_window_ended", "trial_not_expired",
                                                "candidate_not_trial"}
                or type(local.get("changed")) is not bool
                or not isinstance(local.get("before"), dict) or set(local["before"]) != snapshot_fields
                or not isinstance(local.get("after"), dict) or set(local["after"]) != snapshot_fields
                or local["changed"] != (clean["status"] == "updated")):
            raise AgendaError("result_invalid")
        for snapshot in (local["before"], local["after"]):
            if (not isinstance(snapshot.get("candidate_id"), str) or type(snapshot.get("revision")) is not int
                    or not isinstance(snapshot.get("state"), str) or type(snapshot.get("review_required")) is not bool
                    or type(snapshot.get("use_count")) is not int
                    or not isinstance(snapshot.get("applicability_sha256"), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", snapshot["applicability_sha256"])):
                raise AgendaError("result_invalid")
    return clean


def _verified_run_result(conn: sqlite3.Connection, growth: Any, scope: dict[str, Any],
                        scope_key: str, agenda_id: str, result: dict[str, Any]) -> bool:
    source_sha = result.get("source_sha256")
    if source_sha is not None and (not isinstance(source_sha, str) or not re.fullmatch(r"[a-f0-9]{64}", source_sha)):
        return False
    next_source = result.get("next_source")
    if next_source is not None:
        url = _https_url(next_source.get("url")) if isinstance(next_source, dict) else None
        source_ref = next_source.get("source") if isinstance(next_source, dict) else None
        link = re.fullmatch(r"daily_link:([a-f0-9]{64}):([a-f0-9]{64})", source_ref or "")
        qrow = conn.execute(f"SELECT question_id,question_revision,url,action_kind,source_kind,source_hash "
                            f"FROM {TABLE} WHERE scope_key=? AND agenda_id=?",
                            (scope_key, agenda_id)).fetchone()
        qid, qrevision = qrow[:2] if qrow else (None, None)
        own_link = re.fullmatch(r"own-question-link:([a-f0-9]{16}):(\d+):([a-f0-9]{64})", source_ref or "")
        own_link_valid = bool(own_link and qid and own_link.group(1) == hashlib.sha256(qid.encode("utf-8")).hexdigest()[:16]
            and own_link.group(2) == str(qrevision)
            and own_link.group(3) == hashlib.sha256((url or "").encode("utf-8")).hexdigest())
        daily_link_valid = bool(link and link.group(1) == source_sha
            and link.group(2) == hashlib.sha256((url or "").encode("utf-8")).hexdigest())
        if "proof" in next_source:
            if (not qrow or qrow[3] != "public_read"
                    or not qid or result.get("entity_search_strategy", {}).get("outcome") != "candidate_validated"
                    or next_source.get("source") != "public-entity-search:" +
                       str(next_source["proof"].get("strategy_id", "") if isinstance(next_source.get("proof"), dict) else "")
                    or not _valid_entity_search_proof(next_source.get("proof"), url=url,
                        parent_url=qrow[2], parent_hash=source_sha)):
                return False
        elif not (daily_link_valid or own_link_valid):
            return False
        if not url or source_sha is None:
            return False
    strategy_result = result.get("entity_search_strategy")
    if strategy_result is not None:
        item_row = conn.execute(f"SELECT question_id,question_revision,url,action_kind,source_kind,source_hash "
                                f"FROM {TABLE} WHERE scope_key=? AND agenda_id=?",
                                (scope_key, agenda_id)).fetchone()
        if (not QUESTION_ENTITY_SEARCH_RELEASED or not item_row or not item_row[0]
                or type(item_row[1]) is not int or item_row[3] != "public_read"
                or strategy_result.get("source_sha256") != source_sha
                or (item_row[4] == "agenda_entity_review" and source_sha != item_row[5])
                or (strategy_result.get("outcome") == "candidate_validated"
                    and not (isinstance(next_source, dict) and "proof" in next_source))
                or (strategy_result.get("outcome") == "reader_link_selected"
                    and not isinstance(next_source, dict))
                or (strategy_result.get("outcome") == "no_candidate" and next_source is not None)):
            return False
    if result["status"] != "learned":
        # Duplicate review points to an earlier real event/candidate. It must not
        # be represented as a fresh write, but the existing source pair is checked.
        if result["status"] != "no_learning":
            return True
        duplicate_event_id = result.get("duplicate_of_event_id")
        duplicate_candidate_id = result.get("duplicate_of_candidate_id")
        if duplicate_event_id or duplicate_candidate_id:
            return _duplicate_origin_valid(conn, growth, scope, scope_key, result)
        # A no-learning reflection may legitimately stop before creating an event.
        if not result.get("event_id"):
            return True
    event_id, event_hash = result.get("event_id"), result.get("event_hash")
    expected = f"agenda-learning:{scope_key[:16]}:{hashlib.sha256(agenda_id.encode('utf-8')).hexdigest()[:32]}"
    if event_id != expected or not isinstance(event_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", event_hash):
        return False
    try:
        growth._validate_source(conn, scope_key, event_id, event_hash)
    except Exception:
        return False
    candidate_id, revision = result.get("candidate_id"), result.get("revision")
    if result["status"] == "learned" and (not isinstance(candidate_id, str) or type(revision) is not int):
        return False
    if candidate_id:
        candidate = growth.get_candidate(conn, scope, candidate_id, read_only=True)
        metadata = candidate.get("metadata") if isinstance(candidate, dict) else None
        if (candidate is None or candidate.get("revision") != revision
                or candidate.get("state") not in {"candidate", "trial", "retained"}
                or not isinstance(metadata, dict) or metadata.get("source_event_id") != event_id
                or metadata.get("source_hash") != event_hash):
            return False
    return True


def finish_item(root: str | Path, scope: dict[str, Any], agenda_id: str, claim_token: str,
                result: dict[str, Any], *, now: str | datetime | None = None) -> dict[str, Any]:
    """CAS-finish one item and retain only a small result pointer/summary."""
    if not isinstance(agenda_id, str) or not re.fullmatch(r"[a-f0-9]{32}", agenda_id):
        raise AgendaError("agenda_id_invalid")
    if not isinstance(claim_token, str) or not re.fullmatch(r"[a-f0-9]{32}", claim_token):
        raise AgendaError("claim_token_invalid")
    clean = _safe_result(result)
    stamp = _stamp(now)
    question_index, _question_status = _own_question_index(root, scope)
    conn, scope_key, _scope_json, _catalog, _learning, growth = _open(root, scope, write=True)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(f"SELECT status,claim_token,last_claim_token,result_hash,source_kind,source_id,source_hash,source_revision,candidate_id,revision,question,url,started_at,action_kind,last_trigger_id,lease_until,question_id,question_revision,seed_source,attempt_count,updated_at,attempt_history_json "
                           f"FROM {TABLE} WHERE scope_key=? AND agenda_id=?", (scope_key, agenda_id)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return {"status": "not_found"}
        clean.pop("trigger_id", None)
        if row[14] is not None:
            clean["trigger_id"] = row[14]
        if clean.get("duplicate_of_candidate_id"):
            if not _duplicate_origin_valid(conn, growth, scope, scope_key, clean):
                conn.execute("ROLLBACK")
                return {"status": "result_unverified", "reason": "question_offer_unverified"}
            duplicate_candidate = growth.get_candidate(
                conn, scope, clean["duplicate_of_candidate_id"], read_only=True)
            clean["duplicate_of_revision"] = duplicate_candidate["revision"]
        encoded = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        result_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        if row[2] == claim_token and row[3] is not None:
            if row[3] == result_hash or row[0] in _TERMINAL:
                conn.execute("COMMIT")
                return {"status": row[0], "agenda_id": agenda_id, "idempotent": row[3] == result_hash}
            conn.execute("ROLLBACK")
            return {"status": "lease_lost"}
        if row[0] not in {"claimed", "running"} or row[1] != claim_token:
            conn.execute("ROLLBACK")
            return {"status": "lease_lost"}
        try:
            if not row[15] or _now(row[15]) <= _now(now):
                conn.execute("ROLLBACK")
                return {"status": "lease_lost"}
        except AgendaError:
            conn.execute("ROLLBACK")
            return {"status": "lease_lost"}
        item = {"agenda_id": agenda_id, "source_kind": row[4], "source_id": row[5], "source_hash": row[6],
                "source_revision": row[7], "candidate_id": row[8], "revision": row[9],
                "question": row[10], "url": row[11], "source": row[18], "action_kind": row[13],
                "question_id": row[16], "question_revision": row[17]}
        if (row[16] and (clean.get("question_id") != row[16]
                         or clean.get("question_revision") != row[17])):
            conn.execute("ROLLBACK")
            return {"status": "result_unverified", "reason": "question_identity_mismatch"}
        if clean.get("question_revisit") is not None and item["action_kind"] != "question_revisit":
            conn.execute("ROLLBACK")
            return {"status": "result_unverified", "reason": "question_revisit_unbound"}
        current_question_state = conn.execute(
            "SELECT revision,state FROM companion_own_questions WHERE scope_key=? AND question_id=?",
            (scope_key, row[16])).fetchone() if row[16] else None
        if clean.get("question_reconsideration") is not None:
            if item["action_kind"] != "question_clue_review":
                conn.execute("ROLLBACK")
                return {"status": "result_unverified", "reason": "question_reconsideration_unbound"}
            if current_question_state != (row[17], "put_aside"):
                conn.execute(f"UPDATE {TABLE} SET status='stale',last_claim_token=claim_token,claim_token=NULL,"
                    "lease_until=NULL,updated_at=? WHERE scope_key=? AND agenda_id=? AND claim_token=?",
                    (stamp, scope_key, agenda_id, claim_token))
                conn.execute("COMMIT")
                return {"status": "stale", "reason": "question_reconsideration_revision_conflict"}
        elif (item["action_kind"] == "question_clue_review" and clean.get("status") == "no_learning"
                and current_question_state == (row[17], "put_aside")):
            conn.execute("ROLLBACK")
            return {"status": "result_unverified", "reason": "question_reconsideration_required"}
        if clean.get("question_clue_decisions"):
            import companion_question_clues as question_clues
            try:
                if not row[16] or question_index.get(row[16], {}).get("revision") != row[17]:
                    raise ValueError("question_clue_unbound")
                question_clues.verify_stored_decisions(root, scope, row[16], row[17], clean["question_clue_decisions"])
            except ValueError:
                conn.execute("ROLLBACK")
                return {"status": "result_unverified", "reason": "clue_decision_unverified"}
        if not row[16] and any(clean.get(key) is not None for key in (
                "question_progress", "question_finding", "question_quote", "remaining_unknown",
                "question_disposition_reason")):
            conn.execute("ROLLBACK")
            return {"status": "result_unverified", "reason": "question_progress_unverified"}
        if clean.get("question_offer") is not None:
            if (not QUESTION_FOLLOW_RELEASED or row[13] != "public_read"
                    or clean.get("status") not in {"learned", "no_learning"}
                    or not row[12] or not isinstance(row[14], str) or not _safe_trigger_id(row[14])
                    or clean.get("trigger_id") != row[14]
                    or clean.get("source") != item["url"]
                    or not isinstance(clean.get("source_sha256"), str)
                    or not re.fullmatch(r"[a-f0-9]{64}", clean["source_sha256"])):
                conn.execute("ROLLBACK")
                return {"status": "result_unverified"}
        fresh = _current_item(conn, scope, scope_key, item, growth, question_index=question_index)
        if (fresh and row[16] and item["action_kind"] == "public_read"
                and clean.get("status") in {"learned", "no_learning"}
                and clean.get("source") != item["url"]):
            conn.execute("ROLLBACK")
            return {"status": "result_unverified", "reason": "question_source_mismatch"}
        if fresh and item["action_kind"] == "link_discovery" and clean["status"] == "no_learning":
            if (clean.get("reason") not in {"link_discovery", "no_relevant_link", "source_changed"}
                    or clean.get("parent_source_sha256") != item["source_hash"]
                    or not isinstance(clean.get("source_sha256"), str)
                    or clean.get("event_id") or clean.get("event_hash") or clean.get("candidate_id")
                    or clean.get("duplicate_of_event_id") or clean.get("duplicate_of_candidate_id")
                    or ((clean["reason"] == "no_relevant_link") != (clean.get("next_source") is None))
                    or (row[16] and (clean.get("question_progress") not in {None, "put_aside"}
                                    or clean.get("discovery_status") !=
                                    ("links_found" if clean.get("next_source") else "no_public_source")))):
                conn.execute("ROLLBACK")
                return {"status": "result_unverified"}
        if fresh and row[16] and item["action_kind"] == "public_read":
            progress = clean.get("question_progress")
            if (clean.get("status") in {"learned", "no_learning"}
                    and (not isinstance(clean.get("source_sha256"), str)
                         or clean.get("source") != item["url"])
                    or progress in {"partial", "answered"} and not isinstance(clean.get("source_sha256"), str)
                    or progress == "put_aside" and not clean.get("question_disposition_reason")):
                conn.execute("ROLLBACK")
                return {"status": "result_unverified"}
        if fresh and item["action_kind"] == "question_clue_review":
            prohibited = {"source", "source_sha256", "event_id", "event_hash", "candidate_id", "next_source",
                          "question_progress", "question_finding", "question_quote", "remaining_unknown",
                          "question_disposition_reason", "question_offer", "brain_decision_summary"}
            if (any(clean.get(key) is not None for key in prohibited)
                    or clean["status"] not in {"no_learning", "failed"}
                    or clean["status"] == "no_learning" and (
                        clean.get("reason") != "clue_reviewed"
                        or len(clean.get("question_clue_decisions", [])) != 1
                        or row[5] != "question-clue:" + clean["question_clue_decisions"][0]["clue_id"]
                        or row[6] != clean["question_clue_decisions"][0]["clue_hash"])):
                conn.execute("ROLLBACK")
                return {"status": "result_unverified", "reason": "clue_review_result_unverified"}
        if fresh and item["action_kind"] == "question_revisit":
            import companion_question_revisit as revisit
            prohibited = {"source", "source_sha256", "event_id", "event_hash", "candidate_id", "next_source",
                          "question_progress", "question_finding", "question_quote", "remaining_unknown",
                          "question_disposition_reason", "question_offer", "brain_decision_summary", "question_clue_decisions"}
            basis = revisit._basis(conn, scope_key, question_index[row[16]])
            if (any(clean.get(key) is not None for key in prohibited)
                    or clean["status"] not in {"no_learning", "failed"}
                    or clean["status"] == "no_learning" and (
                        clean.get("reason") != "question_revisited" or not isinstance(clean.get("question_revisit"), dict)
                        or clean["question_revisit"]["read_agenda_ids"] !=
                            [entry["agenda_id"] for entry in basis[0]["actual_reads"]])):
                conn.execute("ROLLBACK")
                return {"status": "result_unverified", "reason": "question_revisit_unverified"}
        if fresh and not _verified_run_result(conn, growth, scope, scope_key, agenda_id, clean):
            conn.execute("ROLLBACK")
            return {"status": "result_unverified"}
        final_status = clean["status"] if fresh else "stale"
        if clean["status"] == "failed" and fresh:
            final_status = "retryable"
        history_json = row[21]
        history_item = {**item, "action_kind": row[13], "question_id": row[16],
                        "question_revision": row[17]}
        entry = _history_entry(clean, result_hash, history_item, attempt_no=row[19],
                               started_at=row[12], completed_at=stamp, trigger_id=row[14])
        if entry is not None:
            history_json = _append_attempt_history(history_json, entry, history_item)
        cursor = conn.execute(f"""UPDATE {TABLE} SET status=?,claim_token=NULL,last_claim_token=?,lease_until=NULL,
            result_json=?,result_hash=?,attempt_history_json=?,updated_at=?
            WHERE scope_key=? AND agenda_id=? AND claim_token=?""",
            (final_status, claim_token, encoded, result_hash, history_json, stamp, scope_key, agenda_id, claim_token))
        if cursor.rowcount != 1:
            conn.execute("ROLLBACK")
            return {"status": "lease_lost"}
        started = row[12]
        reconsideration_receipt = None
        if fresh and clean.get("question_reconsideration") is not None:
            store = _load_module("own_questions")
            reconsideration_receipt = store._record_reconsideration(
                conn, scope_key, row[16], row[17], agenda_id, now=stamp)
        conn.execute("COMMIT")
        return {"status": final_status, "agenda_id": agenda_id,
                **({"reason": "source_changed_before_finish"} if not fresh else {}),
                **({"trigger_id": row[14]} if row[14] else {}), "idempotent": False,
                **({"question_reconsideration": reconsideration_receipt} if reconsideration_receipt else {})}
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

