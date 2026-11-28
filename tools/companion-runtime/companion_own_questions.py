"""Scope-bound store for Nai's own unresolved questions.

Questions are distinct from durable growth candidates and from the learning
agenda. This module stores verified source pointers, bounded findings and
agenda links in the existing companion memory catalog.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

import companion_growth_store as growth
import companion_learning as learning
import companion_memory_catalog as catalog


QUESTIONS = "companion_own_questions"
HISTORY = "companion_own_question_history"
STATES = {"open", "partial", "answered", "put_aside"}
_ID = re.compile(r"[a-f0-9]{32}\Z")
_HASH = re.compile(r"[a-f0-9]{64}\Z")


def _stamp(value: str | datetime | None = None) -> str:
    if value is None:
        instant = datetime.now(timezone.utc)
    elif isinstance(value, datetime):
        instant = value
    elif isinstance(value, str):
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError("timestamp_invalid")
    if instant.tzinfo is None:
        raise ValueError("timestamp_invalid")
    return instant.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _scope(scope: dict[str, Any]) -> tuple[str, str]:
    key, encoded = growth.normalize_scope(scope)
    return key, encoded


def _registered(conn: sqlite3.Connection, key: str, encoded: str) -> None:
    learning._validate_catalog_scope(conn, encoded)
    row = conn.execute("SELECT scope_json FROM learning_scopes WHERE scope_key=?", (key,)).fetchone()
    if row is None or row[0] != encoded:
        raise ValueError("scope_unregistered")


def _schema(conn: sqlite3.Connection) -> None:
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {QUESTIONS}(
        scope_key TEXT NOT NULL, question_id TEXT NOT NULL, revision INTEGER NOT NULL,
        identity_key TEXT NOT NULL, question TEXT NOT NULL, why_care TEXT NOT NULL,
        unknown_json TEXT NOT NULL, state TEXT NOT NULL, first_occurred_at TEXT NOT NULL,
        registered_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_progress_at TEXT,
        public_topic TEXT, public_topic_kind TEXT, public_topic_url TEXT,
        sources_json TEXT NOT NULL, materials_json TEXT NOT NULL, findings_json TEXT NOT NULL,
        agenda_ids_json TEXT NOT NULL,
        PRIMARY KEY(scope_key,question_id), UNIQUE(scope_key,identity_key),
        FOREIGN KEY(scope_key) REFERENCES learning_scopes(scope_key))""")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {HISTORY}(
        scope_key TEXT NOT NULL, action_id TEXT NOT NULL, question_id TEXT NOT NULL,
        revision INTEGER NOT NULL, payload_hash TEXT NOT NULL, event_json TEXT NOT NULL,
        created_at TEXT NOT NULL, PRIMARY KEY(scope_key,action_id),
        FOREIGN KEY(scope_key,question_id) REFERENCES {QUESTIONS}(scope_key,question_id))""")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _load_exploration_reader():
    plugin = Path(__file__).resolve().parents[2] / "plugins" / "gptniang-core"
    if str(plugin) not in sys.path:
        sys.path.insert(0, str(plugin))
    import persona_experiences
    return persona_experiences


def _owner_scope(root: Path, scope: dict[str, Any]) -> bool:
    if scope.get("kind") != "private":
        return False
    try:
        import companion_daily_learning as daily
        daily._verify_primary_binding(root, scope)
        return True
    except Exception:
        return False


def _resolve_exploration(root: Path, scope: dict[str, Any], record_id: str) -> dict[str, Any] | None:
    """Resolve only an exact record through the canonical owner exploration reader."""
    if not isinstance(record_id, str) or not re.fullmatch(r"nai-explore-[a-f0-9]{32}", record_id):
        return None
    if not _owner_scope(root, scope):
        return None
    try:
        reader = _load_exploration_reader()
        helper = reader._load_exploration_helper()
        matches = []
        for root_value in reader._canonical_roots():
            safe_root = reader._safe_root(root_value)
            if safe_root is None:
                continue
            directory = safe_root / record_id
            if directory.is_symlink() or not directory.is_dir() or directory.resolve(strict=True) != directory:
                continue
            file = directory / "EXPERIENCE.json"
            info = file.stat(follow_symlinks=False)
            if not file.is_file() or file.is_symlink() or info.st_size > 32768 or file.resolve(strict=True) != file:
                continue
            raw = file.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            record = helper._load_prior_record(safe_root, record_id, require_interest=True)
            if record.get("id") != record_id:
                continue
            matches.append((digest, record))
        if len(matches) != 1:
            return None
        digest, record = matches[0]
        occurred = record.get("_occurred_at")
        if not isinstance(occurred, datetime) or occurred.tzinfo is None:
            return None
        return {"kind": "exploration", "event_id": record_id, "record_id": record_id,
                "source_hash": digest, "occurred_at": occurred.astimezone(timezone.utc).isoformat(),
                "source_fact_excerpt": record.get("observed_quote", ""),
                "feeling_at_time": record.get("feeling", ""),
                "follow_up_interest": record.get("next_interest", ""),
                "sources": record.get("sources", [])}
    except Exception:
        return None


def resolve_exploration_ref(root: str | Path, scope: dict[str, Any], record_id: str) -> dict[str, Any] | None:
    """Return a hash-bound owner exploration reference for explicit migration."""
    try:
        return _resolve_exploration(Path(root).resolve(strict=True), scope, record_id)
    except Exception:
        return None


def _verified_source(conn: sqlite3.Connection, root: Path, scope: dict[str, Any], ref: Any) -> dict[str, Any]:
    if not isinstance(ref, dict) or ref.get("kind") not in {"experience_event", "exploration"}:
        raise ValueError("source_ref_invalid")
    if ref["kind"] == "exploration":
        if set(ref) - {"kind", "event_id", "record_id", "source_hash", "occurred_at", "evidence_role", "quote"}:
            raise ValueError("source_ref_invalid")
        canonical = _resolve_exploration(root, scope, ref["record_id"])
        if (not canonical or canonical["event_id"] != ref["event_id"]
                or canonical["source_hash"] != ref["source_hash"]
                or canonical["occurred_at"] != ref["occurred_at"]):
            raise ValueError("source_unavailable")
        role, quote = ref.get("evidence_role"), ref.get("quote")
        field = "feeling_at_time" if role == "interest_basis" else "follow_up_interest" if role == "question_basis" else None
        if field is None or not isinstance(quote, str) or not quote.strip() or quote not in canonical.get(field, ""):
            raise ValueError("source_quote_unverified")
        return {key: canonical[key] for key in ("kind", "event_id", "source_hash", "occurred_at")} | {"evidence_role": role}
    if set(ref) - {"kind", "event_id", "source_hash", "evidence_role", "quote"}:
        raise ValueError("source_ref_invalid")
    event = growth._validate_source(conn, growth.normalize_scope(scope)[0], ref["event_id"], ref["source_hash"])
    if event.get("event_kind") not in {"chat", "exploration"}:
        raise ValueError("source_kind_invalid")
    if event.get("outcome") not in {"accepted", "settled", "review"}:
        if not (event.get("event_kind") == "chat" and event.get("outcome") == "silent"):
            raise ValueError("source_outcome_invalid")
    if event.get("event_kind") == "chat" and event.get("outcome") not in {"accepted", "silent"}:
        raise ValueError("chat_not_accepted")
    role, quote = ref.get("evidence_role"), ref.get("quote")
    if not isinstance(quote, str) or not quote.strip() or role not in {"interest_basis", "question_basis"}:
        raise ValueError("source_quote_invalid")
    try:
        from companion_growth_bridge import verify_question_quote
        verified = verify_question_quote(root, scope, ref["event_id"], ref["source_hash"], role, quote)
    except Exception as exc:
        raise ValueError("source_quote_unverified") from exc
    if not isinstance(verified, dict) or verified.get("status") != "ok":
        raise ValueError("source_quote_unverified")
    evidence_origin = verified.get("evidence_origin")
    proof_ref = verified.get("proof_ref")
    if (event.get("event_kind") == "chat" and event.get("outcome") == "silent"
            and role == "interest_basis"):
        # A silent transport outcome is admissible only when the exact same turn
        # contains a real, accepted internal decision with explicit interest.
        if (evidence_origin != "internal_decision" or not isinstance(proof_ref, str)
                or not proof_ref or len(proof_ref) > 160):
            raise ValueError("silent_interest_unverified")
    stamp = event.get("occurred_at")
    _stamp(stamp)
    result = {"kind": "experience_event", "event_id": event["event_id"],
            "source_hash": event["source_hash"], "occurred_at": stamp,
            "source_type": event["event_kind"], "outcome": event.get("outcome"),
            "evidence_role": role}
    if evidence_origin in {"internal_decision", "accepted_reply"} and isinstance(proof_ref, str) and proof_ref:
        result["evidence_origin"] = evidence_origin
        result["proof_ref"] = proof_ref
    return result


def _clean_question(proposal: Any) -> dict[str, Any]:
    required = {"question", "why_care", "unknown", "source_refs", "own_interest"}
    allowed = required | {"public_topic", "public_topic_kind"}
    if not isinstance(proposal, dict) or required - set(proposal) or set(proposal) - allowed:
        raise ValueError("proposal_shape_invalid")
    question, why, unknown = (proposal.get(name) for name in ("question", "why_care", "unknown"))
    if (proposal.get("own_interest") is not True or not isinstance(question, str) or not question.strip()
            or len(question.strip()) > 300 or not isinstance(why, str) or not why.strip() or len(why.strip()) > 240
            or not isinstance(unknown, str) or not unknown.strip() or len(unknown.strip()) > 500):
        raise ValueError("own_interest_evidence_required")
    refs = proposal.get("source_refs")
    if not isinstance(refs, list) or not 1 <= len(refs) <= 6:
        raise ValueError("source_refs_invalid")
    public_topic = proposal.get("public_topic")
    public_kind = proposal.get("public_topic_kind")
    public_url = None
    public_status = "no_public_source"
    if isinstance(public_topic, str) and isinstance(public_kind, str):
        # Reuse FOLLOW's one source selection policy. It returns no source when the
        # topic is absent, ambiguous, private, or outside its fixed public indexes.
        try:
            from companion_learning_agenda import validate_public_topic, public_topic_search_url
            checked = validate_public_topic(public_topic, public_kind)
            if checked is not None:
                normalized_kind, normalized_topic = checked
                public_url = public_topic_search_url(normalized_topic, normalized_kind)
                if public_url:
                    public_topic, public_kind, public_status = normalized_topic, normalized_kind, "ready"
        except Exception:
            pass
    return {"question": question.strip(), "why_care": why.strip(), "unknown": unknown.strip(),
            "source_refs": refs, "own_interest": True,
            "public_topic": public_topic.strip() if isinstance(public_topic, str) and public_status == "ready" else None,
            "public_topic_kind": public_kind if public_status == "ready" else None,
            "public_topic_url": public_url, "public_topic_status": public_status}


def _identity_key(question: str) -> str:
    normalized = "".join(char for char in question.casefold() if char.isalnum())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _record(row: tuple[Any, ...]) -> dict[str, Any]:
    keys = ("scope_key", "question_id", "revision", "identity_key", "question", "why_care",
            "unknown_json", "state", "first_occurred_at", "registered_at", "updated_at", "last_progress_at",
            "public_topic", "public_topic_kind", "public_topic_url",
            "sources_json", "materials_json", "findings_json", "agenda_ids_json")
    value = dict(zip(keys, row))
    for field, target in (("unknown_json", "unknown"), ("sources_json", "sources"),
                          ("materials_json", "materials"), ("findings_json", "findings"),
                          ("agenda_ids_json", "agenda_ids")):
        value[target] = json.loads(value.pop(field))
    return {key: val for key, val in value.items() if key not in {"identity_key", "scope_key"}}


def offer(root: str | Path, scope: dict[str, Any], proposal: dict[str, Any],
          now: str | datetime | None = None) -> dict[str, Any]:
    """Create or merge a source-verified question proposed by the same reflection."""
    root_path = Path(root).resolve(strict=True)
    key, encoded = _scope(scope)
    clean = _clean_question(proposal)
    stamp = _stamp(now)
    conn = growth.open_growth_store(root_path)
    try:
        _registered(conn, key, encoded)
        _schema(conn)
        refs = []
        initial_materials = []
        initial_agenda_ids = []
        source_kinds = {ref.get("kind") for ref in clean["source_refs"]
                        if isinstance(ref, dict) and isinstance(ref.get("kind"), str)}
        if "agenda_result" in source_kinds:
            if source_kinds != {"agenda_result"}:
                raise ValueError("source_ref_mixed_kinds")
            refs, agenda_occurred_at, material = _verified_agenda_offer(root_path, scope, proposal, clean)
            first = agenda_occurred_at
            initial_materials = [material]
            initial_agenda_ids = [material["agenda_id"]]
            evidence_roles = {ref.get("evidence_role") for ref in refs}
        elif "daily_attempt" in source_kinds:
            if source_kinds != {"daily_attempt"}:
                raise ValueError("source_ref_mixed_kinds")
            refs, daily_occurred_at, material = _verified_daily_attempt_offer(root_path, scope, proposal, clean)
            first = daily_occurred_at
            initial_materials = [material]
            evidence_roles = {ref.get("evidence_role") for ref in refs}
        else:
            evidence_roles = set()
            silent_interest_sources = set()
            question_basis_sources = set()
            for ref in clean["source_refs"]:
                verified = _verified_source(conn, root_path, scope, ref)
                evidence_roles.add(verified.get("evidence_role"))
                source_key = (verified.get("event_id"), verified.get("source_hash"))
                if verified.get("evidence_role") == "question_basis":
                    question_basis_sources.add(source_key)
                if (verified.get("evidence_role") == "interest_basis"
                        and verified.get("outcome") == "silent"
                        and verified.get("evidence_origin") == "internal_decision"):
                    silent_interest_sources.add(source_key)
                if verified not in refs:
                    refs.append(verified)
            if not refs:
                raise ValueError("own_interest_evidence_required")
            if not silent_interest_sources.issubset(question_basis_sources):
                raise ValueError("silent_question_basis_mismatch")
            first = min(_stamp(ref["occurred_at"]) for ref in refs)
        if not refs or not {"interest_basis", "question_basis"}.issubset(evidence_roles):
            raise ValueError("own_interest_evidence_required")
        identity = _identity_key(clean["question"])
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(f"SELECT question_id,revision,question,why_care,unknown_json,state,first_occurred_at,registered_at,updated_at,last_progress_at,public_topic,public_topic_kind,public_topic_url,sources_json,materials_json,findings_json,agenda_ids_json FROM {QUESTIONS} WHERE scope_key=? AND identity_key=?", (key, identity)).fetchone()
        if row is None:
            qid = hashlib.sha256(f"{key}\0{identity}".encode("utf-8")).hexdigest()[:32]
            sources = refs
            unknown = clean["unknown"]
            findings = []
            payload = {"kind": "opened", "question": clean["question"], "why_care": clean["why_care"],
                       "unknown": clean["unknown"], "sources": refs, "migrated_at": stamp}
            conn.execute(f"""INSERT INTO {QUESTIONS} VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (key, qid, 1, identity, clean["question"], clean["why_care"], _json(unknown), "open", first,
                 stamp, stamp, None, clean["public_topic"], clean["public_topic_kind"], clean["public_topic_url"],
                 _json(sources), _json(initial_materials), _json(findings), _json(initial_agenda_ids)))
            action = "opened"
            revision = 1
        else:
            qid, old_rev, old_question, old_why, unknown_json, state, first_at, registered_at, updated_at, last_progress_at, old_topic, old_topic_kind, old_topic_url, sources_json, materials_json, findings_json, agenda_json = row
            if state in {"answered", "put_aside"}:
                conn.execute("ROLLBACK")
                current_item = next((item for item in list_questions(root_path, scope, limit=100)["items"]
                                     if item["question_id"] == qid), None)
                return {"status": "closed", "question_id": qid, "revision": old_rev,
                        "state": state, "item": current_item}
            sources = json.loads(sources_json)
            materials = json.loads(materials_json)
            agenda_ids = json.loads(agenda_json)
            for ref in refs:
                if ref.get("kind") == "agenda_result":
                    prior_result = next((old for old in sources if old.get("kind") == "agenda_result"
                                         and old.get("agenda_id") == ref.get("agenda_id")), None)
                    if prior_result and prior_result.get("result_hash") != ref.get("result_hash"):
                        raise ValueError("agenda_result_changed")
                if ref.get("kind") == "daily_attempt":
                    prior_attempt = next((old for old in sources if old.get("kind") == "daily_attempt"
                                          and old.get("event_id") == ref.get("event_id")), None)
                    if prior_attempt and prior_attempt.get("result_hash") != ref.get("result_hash"):
                        raise ValueError("daily_attempt_result_changed")
            seen = {(ref.get("kind"), ref.get("event_id"), ref.get("source_hash"), ref.get("evidence_role")) for ref in sources}
            added = [ref for ref in refs if (ref["kind"], ref["event_id"], ref["source_hash"], ref.get("evidence_role")) not in seen]
            if not added:
                conn.execute("ROLLBACK")
                current_item = next((item for item in list_questions(root_path, scope, limit=100)["items"]
                                     if item["question_id"] == qid), None)
                return {"status": "exists", "question_id": qid, "revision": old_rev,
                        "state": state, "item": current_item}
            sources.extend(added)
            for new_material in initial_materials:
                material_identity = ("agenda_id" if "agenda_id" in new_material else "daily_attempt_id")
                if not any(existing.get(material_identity) == new_material[material_identity] for existing in materials):
                    materials.append(new_material)
            for new_agenda_id in initial_agenda_ids:
                if new_agenda_id not in agenda_ids:
                    agenda_ids.append(new_agenda_id)
            unknown = json.loads(unknown_json)
            if isinstance(unknown, list):
                unknown = unknown[-1] if unknown else ""
            unknown = clean["unknown"] or unknown
            revision = old_rev + 1
            payload = {"kind": "merged_source", "question_id": qid, "question": old_question,
                       "source_refs": added, "why_care": clean["why_care"], "unknown": clean["unknown"]}
            conn.execute(f"""UPDATE {QUESTIONS} SET revision=?,why_care=?,unknown_json=?,updated_at=?,sources_json=?,materials_json=?,agenda_ids_json=?,
                public_topic=COALESCE(public_topic,?),public_topic_kind=COALESCE(public_topic_kind,?),
                public_topic_url=COALESCE(public_topic_url,?)
                WHERE scope_key=? AND question_id=? AND revision=?""",
                (revision, clean["why_care"], _json(unknown), stamp, _json(sources), _json(materials), _json(agenda_ids), clean["public_topic"],
                 clean["public_topic_kind"], clean["public_topic_url"], key, qid, old_rev))
            action = "merged_source"
        payload_json = _json(payload)
        action_id = hashlib.sha256(f"{key}\0{qid}\0{action}\0{payload_json}".encode()).hexdigest()[:32]
        payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        conn.execute(f"INSERT OR IGNORE INTO {HISTORY} VALUES(?,?,?,?,?,?,?)",
                     (key, action_id, qid, revision, payload_hash, payload_json, stamp))
        conn.execute("COMMIT")
        current_item = next((item for item in list_questions(root_path, scope, limit=100)["items"]
                             if item["question_id"] == qid), None)
        return {"status": action, "question_id": qid, "revision": revision, "state": "open",
                "registered_at": stamp if action == "opened" else registered_at,
                "first_occurred_at": first_at if action != "opened" else first,
                "last_progress_at": None if action == "opened" else last_progress_at,
                "public_topic_status": clean["public_topic_status"], "item": current_item}
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def list_questions(root: str | Path, scope: dict[str, Any], limit: int = 30) -> dict[str, Any]:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit_invalid")
    root_path = Path(root).resolve(strict=True)
    key, encoded = _scope(scope)
    db = catalog._database_path(root_path, create=False)
    conn = catalog._connect_readonly(db)
    try:
        _registered(conn, key, encoded)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if QUESTIONS not in tables:
            return {"status": "empty", "items": []}
        rows = conn.execute(f"""SELECT scope_key,question_id,revision,identity_key,question,why_care,unknown_json,state,
            first_occurred_at,registered_at,updated_at,last_progress_at,public_topic,public_topic_kind,public_topic_url,
            sources_json,materials_json,findings_json,agenda_ids_json
            FROM {QUESTIONS} WHERE scope_key=? ORDER BY updated_at DESC,question_id LIMIT ?""", (key, limit)).fetchall()
        return {"status": "ok" if rows else "empty", "items": [_record(row) for row in rows]}
    finally:
        conn.close()


def _verified_agenda_item(agenda: Any, root: Path, scope: dict[str, Any], agenda_id: str) -> tuple[dict[str, Any], str]:
    """Read one exact persisted agenda row and verify its stored result digest."""
    conn, scope_key, _scope_json, _catalog, _learning, _growth = agenda._open(root, scope, write=False)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (agenda.TABLE,)).fetchone():
            raise ValueError("agenda_result_unverified")
        row = conn.execute(f"""SELECT agenda_id,source_kind,source_id,source_hash,source_revision,
            candidate_id,revision,question,url,status,attempt_count,lease_until,updated_at,result_json,result_hash,
            action_kind,last_trigger_id,started_at,question_id,question_revision,last_progress_at
            FROM {agenda.TABLE} WHERE scope_key=? AND agenda_id=?""", (scope_key, agenda_id)).fetchone()
        if row is None:
            raise ValueError("agenda_result_unverified")
        result = agenda._decode_result(row[13], row[14])
        if result is None:
            raise ValueError("agenda_result_unverified")
        # Reuse the agenda's projection logic for lifecycle fields, but replace its
        # unverified JSON projection with the exact bytes validated against result_hash.
        item = agenda._row_item((*row[:13], row[13], row[15], *row[16:]), now=None)
        item["last_result"] = result
        return item, row[14]
    finally:
        conn.close()


def _verified_agenda_offer(root: Path, scope: dict[str, Any], proposal: dict[str, Any],
                           clean: dict[str, Any]) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    """Derive a question and source pointers only from one exact finished public-read result."""
    refs = proposal.get("source_refs")
    if (not isinstance(refs, list) or len(refs) != 2
            or any(not isinstance(ref, dict) or set(ref) !=
                   {"kind", "agenda_id", "result_hash", "evidence_role"} for ref in refs)):
        raise ValueError("agenda_source_ref_invalid")
    if any(ref.get("kind") != "agenda_result" or not isinstance(ref.get("agenda_id"), str)
           or not _ID.fullmatch(ref["agenda_id"]) or not isinstance(ref.get("result_hash"), str)
           or not _HASH.fullmatch(ref["result_hash"]) for ref in refs):
        raise ValueError("agenda_source_ref_invalid")
    if len({(ref["agenda_id"], ref["result_hash"]) for ref in refs}) != 1:
        raise ValueError("agenda_source_ref_mismatch")
    if any(not isinstance(ref.get("evidence_role"), str)
           or ref["evidence_role"] not in {"interest_basis", "question_basis"} for ref in refs):
        raise ValueError("agenda_source_ref_invalid")
    roles = {ref["evidence_role"] for ref in refs}
    if roles != {"interest_basis", "question_basis"}:
        raise ValueError("agenda_source_ref_invalid")
    agenda_id, supplied_hash = refs[0]["agenda_id"], refs[0]["result_hash"]
    agenda = _load_agenda(root, scope)
    item, result_hash = _verified_agenda_item(agenda, root, scope, agenda_id)
    if result_hash != supplied_hash:
        raise ValueError("agenda_result_hash_mismatch")
    result = item.get("last_result")
    terminal_status = item.get("status")
    if (terminal_status not in {"learned", "no_learning"}
            or result.get("status") != terminal_status
            or item.get("action_kind") != "public_read"
            or not isinstance(item.get("started_at"), str) or not item["started_at"]
            or type(item.get("attempt_count")) is not int or item["attempt_count"] < 1
            or not isinstance(item.get("last_trigger_id"), str) or not item["last_trigger_id"]
            or result.get("trigger_id") != item["last_trigger_id"]):
        raise ValueError("agenda_result_not_question_read")
    source_url = result.get("source")
    source_sha = result.get("source_sha256")
    if (not isinstance(source_url, str) or source_url != item.get("url")
            or agenda._https_url(source_url) is None
            or not isinstance(source_sha, str) or not _HASH.fullmatch(source_sha)):
        raise ValueError("agenda_result_source_unverified")

    question_offer = result.get("question_offer")
    expected_offer_fields = {"question", "why_care", "unknown", "own_interest", "public_topic",
                             "public_topic_kind", "interest_basis_quote", "question_basis_quote"}
    if not isinstance(question_offer, dict) or set(question_offer) != expected_offer_fields:
        raise ValueError("agenda_question_offer_unverified")
    if (question_offer.get("own_interest") is not True
            or not all(isinstance(question_offer.get(field), str) and question_offer[field].strip()
                       for field in ("question", "why_care", "unknown", "interest_basis_quote", "question_basis_quote"))
            or question_offer["public_topic"] is not None and not isinstance(question_offer["public_topic"], str)
            or question_offer["public_topic_kind"] is not None and not isinstance(question_offer["public_topic_kind"], str)
            or len(question_offer["interest_basis_quote"]) > 220
            or len(question_offer["question_basis_quote"]) > 220):
        raise ValueError("agenda_question_offer_unverified")
    follow_up = result.get("follow_up_question")
    normalize = lambda value: " ".join(value.split()) if isinstance(value, str) else None
    if normalize(question_offer["question"]) != normalize(follow_up):
        raise ValueError("agenda_question_followup_mismatch")
    decision = result.get("brain_decision_summary")
    if (not isinstance(decision, dict) or set(decision) != {"attention", "stance"}
            or any(not isinstance(decision.get(field), str) or len(decision[field]) > 160
                   for field in ("attention", "stance"))
            or not any(isinstance(decision.get(field), str)
                       and question_offer["interest_basis_quote"] in decision[field]
                       for field in ("attention", "stance"))):
        raise ValueError("agenda_question_interest_unverified")
    if (not isinstance(follow_up, str)
            or question_offer["question_basis_quote"] not in follow_up):
        raise ValueError("agenda_question_basis_unverified")
    for field in ("question", "why_care", "unknown", "own_interest", "public_topic", "public_topic_kind"):
        if proposal.get(field) != question_offer[field]:
            raise ValueError("agenda_question_offer_mismatch")
    if clean["question"] != question_offer["question"].strip():
        raise ValueError("agenda_question_offer_mismatch")
    if (clean["public_topic"] != question_offer["public_topic"]
            or clean["public_topic_kind"] != question_offer["public_topic_kind"]):
        raise ValueError("agenda_question_offer_mismatch")

    stamp = result.get("completed_at") or item.get("updated_at")
    occurred_at = _stamp(stamp)
    proof_ref = f"agenda-result:{agenda_id}:{result_hash}"
    output_sources = []
    for role in ("interest_basis", "question_basis"):
        output_sources.append({"kind": "agenda_result", "event_id": f"agenda:{agenda_id}",
            "agenda_id": agenda_id, "result_hash": result_hash, "source_hash": source_sha,
            "occurred_at": occurred_at, "source_type": "public_read", "outcome": terminal_status,
            "url": source_url, "evidence_role": role,
            "evidence_origin": "internal_decision" if role == "interest_basis" else "agenda_follow_up",
            "proof_ref": proof_ref})
    material = {"agenda_id": agenda_id, "url": source_url, "sha256": source_sha,
                "read_at": occurred_at}
    return output_sources, occurred_at, material


def _verified_daily_attempt_offer(root: Path, scope: dict[str, Any], proposal: dict[str, Any],
                                  clean: dict[str, Any]) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    """Derive a question only from one exact, terminal owner daily attempt."""
    refs = proposal.get("source_refs")
    required_ref = {"kind", "day", "attempt_no", "result_hash", "evidence_role"}
    if (not isinstance(refs, list) or len(refs) != 2
            or any(not isinstance(ref, dict) or set(ref) != required_ref for ref in refs)):
        raise ValueError("daily_attempt_source_ref_invalid")
    if (any(ref.get("kind") != "daily_attempt" or not isinstance(ref.get("day"), str)
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", ref["day"])
            or type(ref.get("attempt_no")) is not int or ref["attempt_no"] < 1
            or not isinstance(ref.get("result_hash"), str) or not _HASH.fullmatch(ref["result_hash"])
            or ref.get("evidence_role") not in {"interest_basis", "question_basis"}
            for ref in refs)):
        raise ValueError("daily_attempt_source_ref_invalid")
    if len({(ref["day"], ref["attempt_no"], ref["result_hash"]) for ref in refs}) != 1:
        raise ValueError("daily_attempt_source_ref_mismatch")
    if {ref["evidence_role"] for ref in refs} != {"interest_basis", "question_basis"}:
        raise ValueError("daily_attempt_source_ref_invalid")
    if scope.get("kind") != "private":
        raise ValueError("daily_attempt_owner_scope_required")

    import companion_daily_learning as daily
    daily._verify_primary_binding(root, scope)
    day, attempt_no, supplied_hash = refs[0]["day"], refs[0]["attempt_no"], refs[0]["result_hash"]
    database = catalog._database_path(root, create=False)
    if database.is_symlink() or not database.is_file():
        raise ValueError("daily_attempt_unavailable")
    conn = catalog._connect_readonly(database)
    try:
        key, encoded_scope = _scope(scope)
        _registered(conn, key, encoded_scope)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if daily.TABLE not in tables or "companion_daily_learning_attempts" not in tables:
            raise ValueError("daily_attempt_unavailable")
        parent = conn.execute(f"""SELECT status,attempts,claim_token,source_url,source_sha256,updated_at,attempts_json
            FROM {daily.TABLE} WHERE scope_key=? AND day=?""", (key, day)).fetchone()
        child = conn.execute("""SELECT scope_key,day,attempt_no,claim_token,status,question,seed_source,
            requested_url,source_url,source_title,source_sha256,quote,understanding,event_id,event_hash,
            candidate_id,revision,candidate_state,reason,follow_up_question,next_source_json,
            next_source_error,decision_json,started_at,updated_at FROM companion_daily_learning_attempts
            WHERE scope_key=? AND day=? AND attempt_no=?""", (key, day, attempt_no)).fetchone()
        if parent is None or child is None:
            raise ValueError("daily_attempt_unavailable")
        parent_status, parent_attempts, parent_token, parent_url, parent_sha, parent_updated, attempts_json = parent
        (child_scope, child_day, child_no, claim_token, status, child_question, child_seed,
         child_requested_url, source_url, child_title, source_sha, quote, understanding,
         child_event_id, child_event_hash, child_candidate_id, child_revision, child_candidate_state,
         child_reason, follow_up_question, child_next_source_json, child_next_source_error,
         child_decision_json, started_at, updated_at) = child
        if (type(parent_attempts) is not int or parent_attempts < attempt_no
                or child_scope != key or child_day != day or child_no != attempt_no
                or not isinstance(claim_token, str) or not claim_token
                or status not in {"learned", "no_learning"}
                or not isinstance(started_at, str) or not started_at.strip()
                or not isinstance(updated_at, str) or not updated_at.strip()
                or not isinstance(source_url, str) or not isinstance(source_sha, str)
                or not _HASH.fullmatch(source_sha)):
            raise ValueError("daily_attempt_not_terminal_read")
        # The daily row is a mutable head. It only describes this attempt when
        # selecting the latest attempt; older terminal attempts are validated
        # against their immutable history entry and exact child row below.
        if attempt_no == parent_attempts and (parent_status != status or parent_token != claim_token
                or parent_url != source_url or parent_sha != source_sha or parent_updated != updated_at):
            raise ValueError("daily_attempt_not_terminal_read")
        try:
            attempts = json.loads(attempts_json)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("daily_attempt_parent_unverified") from exc
        if not isinstance(attempts, list):
            raise ValueError("daily_attempt_parent_unverified")
        history_numbers = [entry.get("attempt_no") for entry in attempts if isinstance(entry, dict)]
        if (len(history_numbers) != len(attempts)
                or any(type(value) is not int or value < 1 for value in history_numbers)
                or sorted(history_numbers) != list(range(1, parent_attempts + 1))):
            raise ValueError("daily_attempt_parent_unverified")
        matches = [entry for entry in attempts if isinstance(entry, dict)
                   and entry.get("attempt_no") == attempt_no]
        if len(matches) != 1:
            raise ValueError("daily_attempt_parent_unverified")
        attempt = matches[0]
        if attempt.get("claim_token") != claim_token:
            raise ValueError("daily_attempt_parent_unverified")
        if attempt.get("result_hash") != supplied_hash:
            raise ValueError("daily_attempt_result_hash_mismatch")
        hash_payload = dict(attempt)
        hash_payload.pop("result_hash", None)
        calculated_hash = hashlib.sha256(_json(hash_payload).encode("utf-8")).hexdigest()
        if calculated_hash != supplied_hash:
            raise ValueError("daily_attempt_result_hash_invalid")
        if (attempt.get("day") != day or attempt.get("attempt_no") != attempt_no
                or attempt.get("claim_token") != claim_token or attempt.get("status") != status
                or attempt.get("action_kind") != "public_read"
                or attempt.get("started_at") != started_at or attempt.get("updated_at") != updated_at
                or attempt.get("source_url") != source_url or attempt.get("source_sha256") != source_sha
                or attempt.get("question") != child_question or attempt.get("seed_source") != child_seed
                or attempt.get("requested_url") != child_requested_url
                or attempt.get("source_title") != child_title
                or attempt.get("follow_up_question") != follow_up_question
                or attempt.get("quote") != quote or attempt.get("understanding") != understanding
                or attempt.get("event_id") != child_event_id or attempt.get("event_hash") != child_event_hash
                or attempt.get("candidate_id") != child_candidate_id or attempt.get("revision") != child_revision
                or attempt.get("candidate_state") != child_candidate_state or attempt.get("reason") != child_reason
                or attempt.get("next_source_error") != child_next_source_error
                or attempt.get("decision_json") != child_decision_json):
            raise ValueError("daily_attempt_projection_mismatch")
        try:
            child_next_source = json.loads(child_next_source_json) if child_next_source_json else None
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("daily_attempt_projection_mismatch") from exc
        if attempt.get("next_source") != child_next_source:
            raise ValueError("daily_attempt_projection_mismatch")
        question_offer = attempt.get("question_offer")
        expected_fields = {"question", "why_care", "unknown", "own_interest", "public_topic",
                           "public_topic_kind", "interest_basis_quote", "question_basis_quote"}
        if (not isinstance(question_offer, dict) or set(question_offer) != expected_fields
                or question_offer.get("own_interest") is not True
                or not all(isinstance(question_offer.get(field), str) and question_offer[field].strip()
                           for field in ("question", "why_care", "unknown", "interest_basis_quote",
                                         "question_basis_quote"))
                or question_offer.get("public_topic") is not None and not isinstance(question_offer.get("public_topic"), str)
                or question_offer.get("public_topic_kind") is not None and not isinstance(question_offer.get("public_topic_kind"), str)
                or len(question_offer["interest_basis_quote"]) > 160
                or len(question_offer["question_basis_quote"]) > 220):
            raise ValueError("daily_attempt_question_offer_unverified")
        decision = attempt.get("brain_decision_summary")
        if (not isinstance(decision, dict) or set(decision) != {"attention", "stance"}
                or any(not isinstance(decision.get(field), str) or len(decision[field]) > 160
                       for field in ("attention", "stance"))
                or not any(question_offer["interest_basis_quote"] in decision[field]
                           for field in ("attention", "stance"))):
            raise ValueError("daily_attempt_interest_unverified")
        if (not isinstance(follow_up_question, str)
                or " ".join(question_offer["question"].split()) != follow_up_question
                or question_offer["question_basis_quote"] not in follow_up_question):
            raise ValueError("daily_attempt_question_basis_unverified")
        for field in ("question", "why_care", "unknown", "own_interest", "public_topic", "public_topic_kind"):
            if proposal.get(field) != question_offer[field]:
                raise ValueError("daily_attempt_question_offer_mismatch")
        if (clean["question"] != question_offer["question"].strip()
                or clean["public_topic"] != question_offer["public_topic"]
                or clean["public_topic_kind"] != question_offer["public_topic_kind"]):
            raise ValueError("daily_attempt_question_offer_mismatch")
        try:
            import companion_learning_agenda as agenda
            checked_url = agenda._https_url(source_url)
        except Exception:
            checked_url = None
        if checked_url != source_url:
            raise ValueError("daily_attempt_source_unverified")
        occurred_at = _stamp(updated_at)
        safe_id = f"daily-attempt:{day}:{attempt_no}"
        proof_ref = f"{safe_id}:{supplied_hash}"
        output_sources = [{"kind": "daily_attempt", "event_id": safe_id, "day": day,
            "attempt_no": attempt_no, "result_hash": supplied_hash, "source_hash": source_sha,
            "occurred_at": occurred_at, "source_type": "public_read", "outcome": status,
            "url": source_url, "evidence_role": role,
            "evidence_origin": "internal_decision" if role == "interest_basis" else "daily_follow_up",
            "proof_ref": proof_ref} for role in ("interest_basis", "question_basis")]
        material = {"daily_attempt_id": f"{day}:{attempt_no}", "url": source_url,
                    "sha256": source_sha, "read_at": occurred_at}
        return output_sources, occurred_at, material
    finally:
        conn.close()


def record_progress(root: str | Path, scope: dict[str, Any], question_id: str,
                    progress: dict[str, Any], now: str | datetime | None = None) -> dict[str, Any]:
    """Append verified agenda progress; only supported conclusions may resolve a question."""
    if not isinstance(question_id, str) or not _ID.fullmatch(question_id) or not isinstance(progress, dict):
        raise ValueError("progress_invalid")
    if set(progress) != {"revision", "agenda_id"}:
        raise ValueError("progress_invalid")
    revision, agenda_id = progress["revision"], progress["agenda_id"]
    if type(revision) is not int or revision < 1 or not isinstance(agenda_id, str) or not _ID.fullmatch(agenda_id):
        raise ValueError("progress_invalid")
    root_path = Path(root).resolve(strict=True)
    key, encoded = _scope(scope)
    conn = growth.open_growth_store(root_path)
    try:
        _registered(conn, key, encoded)
        _schema(conn)
        agenda = _load_agenda(root_path, scope)
        item, result_hash = _verified_agenda_item(agenda, root_path, scope, agenda_id)
        if item.get("status") not in {"learned", "no_learning", "source_unreadable", "no_work", "failed", "stale", "retired", "exhausted"}:
            raise ValueError("agenda_result_unverified")
        if item.get("question_id") != question_id or item.get("question_revision") != revision:
            raise ValueError("agenda_question_mismatch")
        result = item.get("last_result")
        if not isinstance(result, dict):
            raise ValueError("agenda_result_unverified")
        result_status = result.get("status")
        actual_read = (result_status in {"learned", "no_learning"}
            and isinstance(result.get("source_sha256"), str) and _HASH.fullmatch(result["source_sha256"])
            and isinstance(result.get("source"), str) and result["source"].startswith("https://")
            and item.get("action_kind") == "public_read")
        actual_discovery = (item.get("action_kind") == "link_discovery"
            and item.get("status") in {"no_work", "learned", "no_learning"}
            and result.get("discovery_status") in {"links_found", "no_public_source"})
        executed_action = actual_read or actual_discovery
        question_progress = result.get("question_progress")
        state = question_progress if question_progress in {"open", "partial", "answered", "put_aside"} else None
        finding = result.get("question_finding")
        unknown = result.get("remaining_unknown")
        quote = result.get("question_quote")
        disposition_reason = result.get("question_disposition_reason")
        lineage_matches = (result.get("question_id") == question_id
                           and result.get("question_revision") == revision)
        actual_trigger = (isinstance(item.get("started_at"), str) and bool(item["started_at"])
                          and type(item.get("attempt_count")) is int and item["attempt_count"] > 0)
        valid_finding = (isinstance(finding, str) and bool(finding.strip())
                         and isinstance(quote, str) and bool(quote.strip()))
        valid_unknown = isinstance(unknown, str)
        if state and (not lineage_matches or not actual_trigger):
            state, finding, unknown = None, None, None
        if state == "partial" and (not actual_read or not valid_finding or not valid_unknown or not unknown.strip()):
            state, finding, unknown = None, None, None
        if state == "answered" and (not actual_read or not valid_finding or not valid_unknown or unknown.strip()):
            state = "partial" if isinstance(finding, str) and finding.strip() else "open"
            if state == "partial" and not unknown:
                state, finding, unknown = "open", None, None
        if state == "put_aside" and (not isinstance(disposition_reason, str) or not disposition_reason.strip()
                or len(disposition_reason) > 240 or not executed_action
                or item.get("last_trigger_id") is None):
            state, finding, unknown, disposition_reason = None, None, None, None
        if state == "open" and ((finding is not None and finding != "") or (quote is not None and quote != "")):
            state, finding, unknown = None, None, None
        if not executed_action and state:
            state, finding, unknown = None, None, None
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(f"SELECT revision,state,unknown_json,materials_json,findings_json,agenda_ids_json,first_occurred_at,registered_at,last_progress_at FROM {QUESTIONS} WHERE scope_key=? AND question_id=?", (key, question_id)).fetchone()
        if row is None:
            raise ValueError("question_unavailable")
        current, prior_state, unknown_json, materials_json, findings_json, agenda_json, first_at, registered_at, last_progress_at = row
        action_id = hashlib.sha256(f"{key}\0{question_id}\0{agenda_id}\0{result_hash}".encode()).hexdigest()[:32]
        if conn.execute(f"SELECT 1 FROM {HISTORY} WHERE scope_key=? AND action_id=?", (key, action_id)).fetchone():
            conn.execute("ROLLBACK")
            current_item = next((value for value in list_questions(root_path, scope, limit=100)["items"]
                                 if value["question_id"] == question_id), None)
            return {"status": "exists", "question_id": question_id, "revision": current,
                    "state": prior_state, "item": current_item}
        if current != revision:
            raise ValueError("revision_conflict")
        materials, findings, agenda_ids = json.loads(materials_json), json.loads(findings_json), json.loads(agenda_json)
        if agenda_id in agenda_ids:
            raise ValueError("agenda_result_changed")
        material_sha = result.get("source_sha256") if actual_read else None
        material_url = result.get("source") if actual_read else None
        if material_sha and not any(row.get("sha256") == material_sha and row.get("agenda_id") == agenda_id for row in materials):
            materials.append({"agenda_id": agenda_id, "url": material_url,
                              "sha256": material_sha, "read_at": result.get("completed_at") or _stamp(now)})
        if state in {"partial", "answered"} and isinstance(finding, str):
            findings.append({"agenda_id": agenda_id, "finding": finding.strip(),
                             "unknown": unknown.strip() if isinstance(unknown, str) else "",
                             "result_status": result_status, "quote": quote, "source_hash": material_sha})
        elif state == "put_aside":
            findings.append({"agenda_id": agenda_id, "finding": disposition_reason.strip(),
                             "unknown": "", "result_status": result_status,
                             "source_hash": material_sha, "action": "put_aside"})
        if agenda_id not in agenda_ids:
            agenda_ids.append(agenda_id)
        updated_state = state if state and prior_state not in {"answered", "put_aside"} else prior_state
        # question_revision versions the question and its evidence basis, not each
        # attempt. Progress is append-only in HISTORY; keeping this revision stable
        # lets a verified link-discovery result lead to a read child for the same
        # unresolved question without invalidating that child as stale.
        next_revision = current
        next_unknown_json = _json(unknown.strip()) if state in {"partial", "answered"} and isinstance(unknown, str) else unknown_json
        payload = {"kind": "progress", "agenda_id": agenda_id, "question_progress": state,
                   "finding": finding.strip() if isinstance(finding, str) else None,
                   "remaining_unknown": unknown.strip() if isinstance(unknown, str) else None,
                   "question_disposition_reason": disposition_reason,
                   "material_sha256": material_sha, "actual_read": actual_read,
                   "actual_discovery": actual_discovery, "result_hash": result_hash}
        encoded_payload = _json(payload)
        progress_at = (result.get("completed_at") or _stamp(now)) if executed_action else last_progress_at
        conn.execute(f"UPDATE {QUESTIONS} SET revision=?,state=?,unknown_json=?,updated_at=?,last_progress_at=?,materials_json=?,findings_json=?,agenda_ids_json=? WHERE scope_key=? AND question_id=? AND revision=?",
                     (next_revision, updated_state, next_unknown_json, _stamp(now), progress_at, _json(materials), _json(findings), _json(agenda_ids), key, question_id, current))
        conn.execute(f"INSERT OR IGNORE INTO {HISTORY} VALUES(?,?,?,?,?,?,?)",
                     (key, action_id, question_id, next_revision, hashlib.sha256(encoded_payload.encode()).hexdigest(), encoded_payload, _stamp(now)))
        conn.execute("COMMIT")
        current_item = next((value for value in list_questions(root_path, scope, limit=100)["items"]
                             if value["question_id"] == question_id), None)
        return {"status": "recorded", "question_id": question_id, "revision": next_revision,
                "state": updated_state, "registered_at": registered_at, "first_occurred_at": first_at,
                "last_progress_at": progress_at, "actual_read": actual_read,
                "actual_discovery": actual_discovery, "item": current_item}
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _load_agenda(root: Path, scope: dict[str, Any]):
    path = Path(__file__).with_name("companion_learning_agenda.py")
    spec = importlib.util.spec_from_file_location("_own_questions_agenda", path)
    if spec is None or spec.loader is None:
        raise ValueError("agenda_unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

