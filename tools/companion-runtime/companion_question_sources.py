"""Read-only resolution of public source leads already attached to an open question."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit


_QID = re.compile(r"[a-f0-9]{32}\Z")
_HASH = re.compile(r"[a-f0-9]{64}\Z")


def _siblings() -> None:
    directory = str(Path(__file__).resolve().parent)
    if directory not in sys.path:
        sys.path.insert(0, directory)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _safe_public_url(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 240:
        return None
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        if (parsed.scheme.lower() != "https" or not host or parsed.username or parsed.password
                or parsed.query or parsed.fragment or "\\" in value or any(ord(ch) < 32 for ch in value)):
            return None
        host = host.rstrip(".").lower()
        if host in {"localhost", "localhost.localdomain"} or "." not in host or host.endswith((".local", ".internal", ".localhost")):
            return None
        try:
            address = ipaddress.ip_address(host)
            if not address.is_global:
                return None
            return None
        except ValueError:
            pass
        return value
    except (TypeError, ValueError):
        return None


def _lead(question_id: str, url: str, *, origin_ref: dict[str, Any], origin_kind: str,
          origin_record_sha256: str, material_sha256: str | None,
          title: str | None, read_state: str) -> dict[str, Any]:
    identity = {"question_id": question_id, "origin_ref": origin_ref, "url": url,
                "origin_record_sha256": origin_record_sha256,
                "material_sha256": material_sha256}
    strategy_id = "question-lead-" + hashlib.sha256(_json(identity).encode("utf-8")).hexdigest()[:32]
    return {"url": url, "source_hash": material_sha256, "material_sha256": material_sha256,
            "origin_record_sha256": origin_record_sha256, "title": title,
            "title_status": "recorded" if isinstance(title, str) and title.strip() else "not_recorded",
            "origin_ref": origin_ref, "strategy_id": strategy_id, "origin_kind": origin_kind,
            "read_state": read_state}


def _question_row(root: Path, scope: dict[str, Any], question_id: str) -> dict[str, Any] | None:
    _siblings()
    import companion_growth_store as growth
    import companion_learning as learning
    import companion_memory_catalog as catalog
    import companion_own_questions as own

    key, encoded = growth.normalize_scope(scope)
    db = catalog._database_path(root, create=False)
    if db.is_symlink() or not db.is_file():
        return None
    conn = catalog._connect_readonly(db)
    try:
        learning._validate_catalog_scope(conn, encoded)
        registered = conn.execute("SELECT scope_json FROM learning_scopes WHERE scope_key=?", (key,)).fetchone()
        if registered is None or registered[0] != encoded:
            return None
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if own.QUESTIONS not in tables:
            return None
        row = conn.execute(f"""SELECT scope_key,question_id,revision,identity_key,question,why_care,unknown_json,state,
            first_occurred_at,registered_at,updated_at,last_progress_at,public_topic,public_topic_kind,public_topic_url,
            sources_json,materials_json,findings_json,agenda_ids_json FROM {own.QUESTIONS}
            WHERE scope_key=? AND question_id=?""", (key, question_id)).fetchone()
        return own._record(row) if row else None
    finally:
        conn.close()


def _exploration_leads(root: Path, scope: dict[str, Any], question: dict[str, Any],
                       ref: dict[str, Any]) -> list[dict[str, Any]]:
    _siblings()
    import companion_own_questions as own

    event_id, digest = ref.get("event_id"), ref.get("source_hash")
    if (ref.get("kind") != "exploration" or not isinstance(event_id, str)
            or not event_id.startswith("nai-explore-") or not isinstance(digest, str)
            or not _HASH.fullmatch(digest)):
        return []
    verified = own.resolve_exploration_ref(root, scope, event_id)
    if (not isinstance(verified, dict) or verified.get("event_id") != event_id
            or verified.get("source_hash") != digest or verified.get("occurred_at") != ref.get("occurred_at")
            or not isinstance(verified.get("sources"), list)):
        return []
    origin = {"kind": "exploration", "event_id": event_id, "origin_record_sha256": digest,
              "evidence_role": ref.get("evidence_role")}
    output = []
    for source in verified["sources"]:
        url = _safe_public_url(source)
        if not url:
            continue
        # The exploration record authenticates its own excerpt and the link, but
        # it does not store a hash/title for the complete linked webpage.
        output.append(_lead(question["question_id"], url, origin_ref=origin,
            origin_kind="exploration_source", origin_record_sha256=digest,
            material_sha256=None, title=None, read_state="excerpt_only"))
    return output


def _agenda_lead(root: Path, scope: dict[str, Any], question: dict[str, Any],
                 ref: dict[str, Any]) -> dict[str, Any] | None:
    _siblings()
    import companion_own_questions as own
    agenda_id, result_hash = ref.get("agenda_id"), ref.get("result_hash")
    if (ref.get("kind") != "agenda_result" or not isinstance(agenda_id, str)
            or not re.fullmatch(r"[a-f0-9]{32}", agenda_id)
            or not isinstance(result_hash, str) or not _HASH.fullmatch(result_hash)):
        return None
    try:
        item, verified_hash = own._verified_agenda_item(own._load_agenda(root, scope), root, scope, agenda_id)
    except Exception:
        return None
    result = item.get("last_result")
    if (verified_hash != result_hash or not isinstance(result, dict)
            or item.get("status") not in {"learned", "no_learning"}
            or item.get("action_kind") != "public_read"
            or not isinstance(item.get("started_at"), str) or type(item.get("attempt_count")) is not int
            or item["attempt_count"] < 1):
        return None
    url, material_hash = result.get("source"), result.get("source_sha256")
    safe_url = _safe_public_url(url)
    if (safe_url is None or url != item.get("url") or not isinstance(material_hash, str)
            or not _HASH.fullmatch(material_hash) or ref.get("url") != url
            or ref.get("source_hash") != material_hash):
        return None
    source_title = result.get("source_title")
    if not isinstance(source_title, str) or not source_title.strip():
        source_title = None
    origin = {"kind": "agenda_result", "event_id": f"agenda:{agenda_id}",
              "agenda_id": agenda_id, "result_hash": result_hash,
              "origin_record_sha256": result_hash}
    return _lead(question["question_id"], safe_url, origin_ref=origin,
        origin_kind="agenda_public_read", origin_record_sha256=result_hash,
        material_sha256=material_hash, title=source_title, read_state="previously_read")


def _daily_attempt_lead(root: Path, scope: dict[str, Any], question: dict[str, Any],
                        refs: list[dict[str, Any]]) -> dict[str, Any] | None:
    _siblings()
    import companion_growth_store as growth
    import companion_learning as learning
    import companion_memory_catalog as catalog
    import companion_own_questions as own
    import companion_daily_learning as daily
    day, attempt_no, result_hash = refs[0].get("day"), refs[0].get("attempt_no"), refs[0].get("result_hash")
    try:
        if scope.get("kind") != "private":
            return None
        daily._verify_primary_binding(root, scope)
        scope_key, encoded_scope = growth.normalize_scope(scope)
        database = catalog._database_path(root, create=False)
        if database.is_symlink() or not database.is_file():
            return None
        conn = catalog._connect_readonly(database)
        try:
            learning._validate_catalog_scope(conn, encoded_scope)
            registered = conn.execute("SELECT scope_json FROM learning_scopes WHERE scope_key=?",
                                      (scope_key,)).fetchone()
            if registered is None or registered[0] != encoded_scope:
                return None
            row = conn.execute(f"SELECT attempts_json FROM {daily.TABLE} WHERE scope_key=? AND day=?",
                               (scope_key, day)).fetchone()
            attempts = json.loads(row[0]) if row and row[0] else []
        finally:
            conn.close()
        matches = [entry for entry in attempts if isinstance(entry, dict)
                   and entry.get("attempt_no") == attempt_no
                   and entry.get("result_hash") == result_hash]
        if len(matches) != 1 or not isinstance(matches[0].get("question_offer"), dict):
            return None
        offer = matches[0]["question_offer"]
    except Exception:
        return None
    if own._identity_key(question.get("question", "")) != own._identity_key(offer.get("question", "")):
        return None
    proposal = {key: offer.get(key) for key in (
        "question", "why_care", "unknown", "own_interest", "public_topic", "public_topic_kind")}
    proposal["source_refs"] = [{key: ref.get(key) for key in (
        "kind", "day", "attempt_no", "result_hash", "evidence_role")} for ref in refs]
    try:
        clean = own._clean_question(proposal)
        verified, _occurred_at, material = own._verified_daily_attempt_offer(root, scope, proposal, clean)
    except Exception:
        return None
    if not verified or not isinstance(material, dict):
        return None
    by_role = {ref.get("evidence_role"): ref for ref in verified}
    if set(by_role) != {"interest_basis", "question_basis"}:
        return None
    for stored_ref in refs:
        verified_ref = by_role.get(stored_ref.get("evidence_role"))
        fields = ("kind", "event_id", "day", "attempt_no", "result_hash", "source_hash", "url",
                  "occurred_at", "source_type", "outcome", "evidence_role", "evidence_origin", "proof_ref")
        if not isinstance(verified_ref, dict) or any(stored_ref.get(field) != verified_ref.get(field) for field in fields):
            return None
    ref = by_role["question_basis"]
    url = _safe_public_url(material.get("url"))
    digest = material.get("sha256")
    if not url or not isinstance(digest, str) or not _HASH.fullmatch(digest):
        return None
    origin = {"kind": "daily_attempt", "event_id": ref["event_id"], "day": ref["day"],
              "attempt_no": ref["attempt_no"], "result_hash": ref["result_hash"],
              "origin_record_sha256": ref["result_hash"]}
    return _lead(question["question_id"], url, origin_ref=origin,
        origin_kind="daily_public_read", origin_record_sha256=ref["result_hash"],
        material_sha256=digest, title=None, read_state="previously_read")


def _agenda_material_lead(root: Path, scope: dict[str, Any], question: dict[str, Any],
                          material: dict[str, Any]) -> dict[str, Any] | None:
    _siblings()
    import companion_own_questions as own
    agenda_id = material.get("agenda_id")
    if not isinstance(agenda_id, str) or not re.fullmatch(r"[a-f0-9]{32}", agenda_id):
        return None
    try:
        item, result_hash = own._verified_agenda_item(own._load_agenda(root, scope), root, scope, agenda_id)
    except Exception:
        return None
    result = item.get("last_result")
    if (not isinstance(result, dict) or item.get("question_id") != question["question_id"]
            or type(item.get("question_revision")) is not int
            or item["question_revision"] > question.get("revision", 0)
            or item.get("status") not in {"learned", "no_learning"}
            or item.get("action_kind") != "public_read"
            or not isinstance(item.get("started_at"), str) or type(item.get("attempt_count")) is not int
            or item["attempt_count"] < 1):
        return None
    url, digest = result.get("source"), result.get("source_sha256")
    safe_url = _safe_public_url(url)
    if (not safe_url or url != item.get("url") or url != material.get("url")
            or not isinstance(digest, str) or not _HASH.fullmatch(digest)
            or digest != material.get("sha256")):
        return None
    title = result.get("source_title")
    if not isinstance(title, str) or not title.strip():
        title = None
    origin = {"kind": "agenda_result", "event_id": f"agenda:{agenda_id}",
              "agenda_id": agenda_id, "result_hash": result_hash,
              "origin_record_sha256": result_hash}
    return _lead(question["question_id"], safe_url, origin_ref=origin,
        origin_kind="agenda_public_read", origin_record_sha256=result_hash,
        material_sha256=digest, title=title, read_state="previously_read")


def resolve_question_leads(root: str | Path, scope: dict[str, Any], question: str | dict[str, Any]) -> dict[str, Any]:
    """Resolve public URLs from the exact stored question's verified source pointers.

    This function never searches from question prose and never fetches a URL. It
    returns source pointers only; callers must separately read any new material.
    """
    question_id = question if isinstance(question, str) else question.get("question_id") if isinstance(question, dict) else None
    if not isinstance(question_id, str) or not _QID.fullmatch(question_id):
        return {"status": "invalid", "leads": [], "reason": "question_id_invalid"}
    try:
        root_path = Path(root).resolve(strict=True)
        stored = _question_row(root_path, scope, question_id)
    except Exception:
        stored = None
    if stored is None:
        return {"status": "unavailable", "leads": [], "reason": "question_unavailable"}
    sources = stored.get("sources")
    if not isinstance(sources, list):
        return {"status": "unavailable", "leads": [], "reason": "source_pointers_invalid"}
    leads: list[dict[str, Any]] = []
    daily_groups: dict[tuple[str, int, str], list[dict[str, Any]]] = {}
    for ref in sources:
        if not isinstance(ref, dict):
            continue
        if ref.get("kind") == "exploration":
            leads.extend(_exploration_leads(root_path, scope, stored, ref))
        elif ref.get("kind") == "agenda_result":
            lead = _agenda_lead(root_path, scope, stored, ref)
            if lead:
                leads.append(lead)
        elif ref.get("kind") == "daily_attempt":
            day, attempt_no, result_hash = ref.get("day"), ref.get("attempt_no"), ref.get("result_hash")
            if (isinstance(day, str) and type(attempt_no) is int and isinstance(result_hash, str)
                    and _HASH.fullmatch(result_hash)):
                daily_groups.setdefault((day, attempt_no, result_hash), []).append(ref)
    for refs in daily_groups.values():
        lead = _daily_attempt_lead(root_path, scope, stored, refs)
        if lead:
            leads.append(lead)
    materials = stored.get("materials")
    if isinstance(materials, list):
        for material in materials:
            if isinstance(material, dict) and material.get("agenda_id"):
                lead = _agenda_material_lead(root_path, scope, stored, material)
                if lead:
                    leads.append(lead)
    unique: dict[tuple[str, str | None], dict[str, Any]] = {}
    for lead in leads:
        unique.setdefault((lead["url"], lead["material_sha256"]), lead)
    output = sorted(unique.values(), key=lambda item: (item["url"], item["strategy_id"]))
    return {"status": "ok" if output else "no_source", "question_id": question_id,
            "leads": output, "reason": None if output else "no_verified_public_source"}


def validate_public_entity_search(material_source: Any, public_body: Any,
                                  candidate_url: Any) -> dict[str, Any] | None:
    """Validate a same-host NASA search derived from an entity present in public text.

    The endpoint is fixed to the verified NASA homepage ``search`` parameter.
    No caller-supplied endpoint is accepted.
    """
    if not isinstance(material_source, dict) or not isinstance(public_body, str):
        return None
    source_url = _safe_public_url(material_source.get("url"))
    source_hash = material_source.get("source_sha256", material_source.get("material_sha256"))
    if (source_url is None or not isinstance(source_hash, str) or not _HASH.fullmatch(source_hash)
            or urlsplit(source_url).hostname != "science.nasa.gov"
            or len(public_body.encode("utf-8")) > 200_000):
        return None
    try:
        if hashlib.sha256(public_body.encode("utf-8")).hexdigest() != source_hash:
            return None
        parsed = urlsplit(candidate_url)
    except (TypeError, ValueError, UnicodeError):
        return None
    if (parsed.scheme != "https" or parsed.netloc != "science.nasa.gov" or parsed.path != "/"
            or parsed.fragment or parsed.username or parsed.password):
        return None
    try:
        pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True,
                          encoding="utf-8", errors="strict")
    except (ValueError, UnicodeError):
        return None
    if len(pairs) != 1 or pairs[0][0] != "search":
        return None
    query = " ".join(pairs[0][1].split())
    if (not query or len(query) > 100 or any(ord(char) < 32 for char in query)
            or "?" in query or "#" in query):
        return None
    normalized_body = " ".join(public_body.split()).casefold()
    if query.casefold() not in normalized_body:
        return None
    canonical_url = "https://science.nasa.gov/?search=" + quote(query, safe="")
    identity = {"source_url": source_url, "source_sha256": source_hash,
                "query": query, "search_url": canonical_url}
    strategy_id = "public-entity-search-" + hashlib.sha256(_json(identity).encode("utf-8")).hexdigest()[:32]
    return {"status": "candidate_validated", "kind": "public_entity_search", "strategy": "nasa_home_search",
            "strategy_id": strategy_id, "query": query, "url": canonical_url,
            "search_endpoint": "https://science.nasa.gov/", "source_url": source_url,
            "source_sha256": source_hash, "evidence_kind": "discovery"}
