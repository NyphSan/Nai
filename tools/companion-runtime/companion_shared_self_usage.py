"""Host-side cross-catalog usage attribution for shared acquired-self states.

Only a persona-visible self-state summary and source version are read across a
trusted binding. Accepted reply text is checked in memory and never written to
the source catalog; that catalog receives only fixed outcome labels and hashes.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import re
from pathlib import Path
from typing import Any

import companion_growth_store as growth
import companion_learning_usage as usage
import companion_persona_self as persona_self


_CACHED_BASIS = re.compile(
    r"^shared_persona_self_assessment_v1:(?:applied|no_opportunity|unknown):excerpt_sha256=(?:none|[0-9a-f]{64})$")


def _accepted_rows(rows: Any) -> tuple[dict[tuple[str, str, str], str], str | None]:
    if not isinstance(rows, list) or len(rows) > 8:
        raise growth.GrowthStoreError("accepted_reply_invalid")
    result: dict[tuple[str, str, str], str] = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"run_id", "turn_id", "receipt_id", "content"}:
            raise growth.GrowthStoreError("accepted_reply_invalid")
        if any(not isinstance(row[key], str) or not row[key] for key in row):
            raise growth.GrowthStoreError("accepted_reply_invalid")
        if len(row["content"]) > 2400:
            raise growth.GrowthStoreError("accepted_reply_invalid")
        key = (row["run_id"], row["turn_id"], row["receipt_id"])
        if key in result:
            raise growth.GrowthStoreError("accepted_reply_invalid")
        result[key] = row["content"]
    request_ids = {turn_id for _, turn_id, _ in result}
    return result, next(iter(request_ids)) if len(request_ids) == 1 else None


def _trusted_bindings(root: str | Path, target_scope: dict[str, Any]) -> tuple[Path, dict[str, str], list[dict[str, Any]]]:
    target_root = persona_self._path(root)
    target = persona_self._normalize_scope(target_scope)
    bindings = persona_self._trusted_scope_bindings(target_root, target)
    target_key = persona_self._scope_key(target)
    if not any(persona_self._scope_key(item["scope"]) == target_key
               and persona_self._path(item["root"]) == target_root for item in bindings):
        bindings = [{"scope": target, "root": target_root}]
    return target_root, target, bindings


def _candidate_bindings(root, target, request_id, expected_refs=None):
    target_key, _ = growth.normalize_scope(target)
    shared_id = persona_self.shared_request_id(target, request_id)
    target_root, target, bindings = _trusted_bindings(root, target)
    gathered = []
    for binding in bindings:
        source_scope = persona_self._normalize_scope(binding["scope"])
        source_key = persona_self._scope_key(source_scope)
        source_root = persona_self._path(binding["root"])
        is_shared = source_key != target_key
        source_request_id = shared_id if is_shared else request_id
        connection = None
        try:
            connection = persona_self._readonly_growth_connection(source_root)
            has_usage = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                           (usage._TABLE,)).fetchone()
            if not has_usage:
                continue
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({usage._TABLE})")}
            if not {"target_kind", "target_id", "target_version", "stage", "request_id",
                    "run_id", "turn_id", "receipt_id"}.issubset(columns):
                # Legacy schemas cannot contain the typed shared receipt; never migrate on read.
                continue
            rows = connection.execute(f"""SELECT u.candidate_id,u.candidate_revision,u.request_id,
                    r.snapshot_json,c.revision,c.state,c.review_required
                FROM {usage._TABLE} AS u
                JOIN growth_candidates AS c ON c.scope_key=u.scope_key AND c.candidate_id=u.candidate_id
                JOIN growth_revisions AS r ON r.scope_key=u.scope_key AND r.candidate_id=u.candidate_id
                    AND r.revision=u.candidate_revision
                WHERE u.scope_key=? AND u.target_kind='growth_revision' AND u.stage='prompt_assembled'
                    AND u.request_id=? AND u.run_id='' AND u.turn_id='' AND u.receipt_id=''
                    AND c.kind='acquired_self'
                ORDER BY u.created_at DESC,u.candidate_id LIMIT 4""", (source_key, source_request_id)).fetchall()
            for candidate_id, revision, stored_request, snapshot_json, current_revision, state, review_required in rows:
                if (revision != current_revision or state not in {"trial", "retained"} or review_required):
                    continue
                if expected_refs is not None and (candidate_id, revision) not in expected_refs:
                    continue
                try:
                    snapshot = json.loads(snapshot_json)
                except (TypeError, json.JSONDecodeError):
                    continue
                summary = snapshot.get("summary") if isinstance(snapshot, dict) else None
                if not isinstance(summary, str) or not summary.strip():
                    continue
                gathered.append({"candidate_id": candidate_id, "revision": revision,
                    "request_id": stored_request, "summary": summary,
                    "_root": str(source_root), "_source_scope": source_scope,
                    "_source_scope_key": source_key, "_shared": is_shared,
                    "_target_scope_key": target_key})
        finally:
            if connection is not None:
                connection.close()

    # Public state projection revalidates original evidence hashes, policy,
    # visibility and exact binding. It also rejects cross-scope ID collisions.
    if gathered:
        refs = [{"state_id": item["candidate_id"], "revision": item["revision"]} for item in gathered]
        resolved = persona_self.resolve_persona_self_sources(target_root, target, refs)
        if resolved.get("status") != "ok":
            return []
        allowed = {(item["state_id"], item["revision"], item["source_scope_key"], item["root"])
                   for item in resolved["bindings"]}
        gathered = [item for item in gathered if (item["candidate_id"], item["revision"],
            item["_source_scope_key"], str(Path(item["_root"]).resolve(strict=True))) in allowed]
    return gathered


def load_shared_pending(root: str | Path, target_scope: dict[str, Any], request_id: str,
                        accepted_replies: list[dict[str, Any]]) -> dict[str, Any]:
    """Load assembled shared refs for exactly one accepted request/turn.

    `bindings` is host-only and must not be serialized to prompts or UI.
    """
    accepted, bound_turn = _accepted_rows(accepted_replies)
    if (bound_turn != request_id or not accepted or not isinstance(request_id, str)
            or not request_id):
        return {"pending": [], "cached_count": 0, "bindings": [], "status": "unbound"}
    rows = _candidate_bindings(root, target_scope, request_id)
    rows = [item for item in rows if item["_shared"]]
    if len(rows) > persona_self.MAX_ITEMS:
        rows = rows[:persona_self.MAX_ITEMS]
    pending, cached, bindings = [], 0, []
    for item in rows:
        source_root = str(Path(item["_root"]).resolve(strict=True))
        conn = persona_self._readonly_growth_connection(Path(source_root))
        try:
            present = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                   (usage._TABLE,)).fetchone()
            if not present:
                continue
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({usage._TABLE})")}
            if not {"target_kind", "target_id", "target_version", "stage", "request_id",
                    "run_id", "turn_id", "receipt_id", "outcome", "basis", "evidence_ref"}.issubset(columns):
                continue
            scope_key = item["_source_scope_key"]
            prior = conn.execute(f"""SELECT run_id,turn_id,receipt_id,outcome,basis,evidence_ref
                FROM {usage._TABLE} WHERE scope_key=? AND target_kind='growth_revision'
                    AND target_id=? AND target_version=? AND request_id=? AND stage='accepted_reply'
                ORDER BY created_at DESC LIMIT 12""",
                (scope_key,item["candidate_id"],f"rev:{item['revision']}",item["request_id"])).fetchall()
        finally:
            conn.close()
        matched = None
        for row in prior:
            key = (row[0], row[1], row[2])
            if key in accepted:
                matched = (row, accepted[key])
                break
        if matched:
            row, reply = matched
            expected_ref = "sha256:" + hashlib.sha256(reply.encode("utf-8")).hexdigest()
            if (row[5] != expected_ref or row[3] not in usage._OUTCOMES
                    or not isinstance(row[4], str) or not _CACHED_BASIS.fullmatch(row[4])):
                raise growth.GrowthStoreError("shared_receipt_content_conflict")
            cached += 1
            continue
        bindings.append(item)
        pending.append({"candidate_id": item["candidate_id"], "revision": item["revision"],
                        "request_id": item["request_id"], "summary": item["summary"]})
    return {"pending": pending, "cached_count": cached,
            "bindings": bindings, "status": "ok" if pending or cached else "empty"}


def _validated_outcome(conn, scope, item, accepted):
    candidate_id = item.get("candidate_id")
    revision = item.get("revision")
    if (not isinstance(candidate_id, str) or type(revision) is not int
            or item.get("outcome") not in usage._OUTCOMES):
        raise growth.GrowthStoreError("shared_assessment_invalid")
    receipt = (item.get("run_id"), item.get("turn_id"), item.get("receipt_id"))
    if any(not isinstance(value, str) or not value for value in receipt) or receipt not in accepted:
        raise growth.GrowthStoreError("shared_receipt_unaccepted")
    outcome = item["outcome"]
    excerpt = item.get("evidence_excerpt", "")
    if not isinstance(excerpt, str) or len(excerpt) > 240:
        raise growth.GrowthStoreError("shared_excerpt_invalid")
    reply = accepted[receipt]
    if outcome == "applied":
        if len(excerpt.strip()) < 4 or excerpt.strip() not in reply:
            raise growth.GrowthStoreError("shared_excerpt_not_in_reply")
    elif excerpt:
        raise growth.GrowthStoreError("shared_excerpt_unexpected")
    excerpt_digest = hashlib.sha256(excerpt.strip().encode("utf-8")).hexdigest() if excerpt else "none"
    basis = f"shared_persona_self_assessment_v1:{outcome}:excerpt_sha256={excerpt_digest}"
    reply_digest = hashlib.sha256(reply.encode("utf-8")).hexdigest()
    return candidate_id, revision, receipt, outcome, basis, "sha256:" + reply_digest


def persist_shared_assessments(root: str | Path, target_scope: dict[str, Any], request_id: str,
                               accepted_replies: list[dict[str, Any]], assessments: list[dict[str, Any]],
                               bindings: list[dict[str, Any]]) -> dict[str, Any]:
    """Persist only receipt-bound, body-free usage outcomes at source catalogs."""
    accepted, bound_turn = _accepted_rows(accepted_replies)
    if (bound_turn != request_id or not accepted or not isinstance(assessments, list)
            or not isinstance(bindings, list) or len(assessments) > persona_self.MAX_ITEMS):
        raise growth.GrowthStoreError("shared_assessment_invalid")
    current = _candidate_bindings(root, target_scope, request_id,
        expected_refs={(item.get("candidate_id"), item.get("revision")) for item in assessments
                       if isinstance(item, dict)})
    # Only shared refs are handled here. Local refs continue through the existing bridge path.
    current = [item for item in current if item["_shared"]]
    current_by_identity = {(item["candidate_id"], item["revision"]): item for item in current}
    supplied_by_identity = {(item.get("candidate_id"), item.get("revision")): item
                            for item in bindings if isinstance(item, dict)}
    normalized = []
    for item in assessments:
        if (not isinstance(item, dict)
                or set(item) not in ({"candidate_id", "revision", "run_id", "turn_id", "receipt_id",
                    "outcome", "evidence_excerpt"}, {"candidate_id", "revision", "request_id", "run_id",
                    "turn_id", "receipt_id", "outcome", "evidence_excerpt"})):
            raise growth.GrowthStoreError("shared_assessment_invalid")
        identity = (item["candidate_id"], item["revision"])
        if identity not in current_by_identity or identity not in supplied_by_identity:
            raise growth.GrowthStoreError("shared_binding_mismatch")
        expected_source = current_by_identity[identity]
        supplied_source = supplied_by_identity[identity]
        if (supplied_source.get("_source_scope_key") != expected_source["_source_scope_key"]
                or str(Path(supplied_source.get("_root", "")).resolve(strict=True))
                   != str(Path(expected_source["_root"]).resolve(strict=True))
                or item.get("request_id", expected_source["request_id"]) != expected_source["request_id"]):
            raise growth.GrowthStoreError("shared_scope_revision_mismatch")
        if item.get("turn_id") != bound_turn:
            raise growth.GrowthStoreError("shared_request_mismatch")
        normalized.append((expected_source, _validated_outcome(None, None, item, accepted)))
    if not normalized:
        return {"status": "ok", "recorded": 0, "applied": 0, "duplicates": 0}

    connections: dict[str, sqlite3.Connection] = {}
    savepoint = "shared_self_outcome"
    recorded = applied = duplicates = 0
    try:
        for binding, _ in normalized:
            source_root = str(Path(binding["_root"]).resolve(strict=True))
            if source_root not in connections:
                connections[source_root] = growth.open_growth_store(source_root)
        for conn in connections.values():
            conn.execute(f"SAVEPOINT {savepoint}")
        for binding, outcome_data in normalized:
            candidate_id, revision, receipt, outcome, basis, evidence_ref = outcome_data
            conn = connections[str(Path(binding["_root"]).resolve(strict=True))]
            scope_key, _ = growth.normalize_scope(binding["_source_scope"])
            target_version = f"rev:{revision}"
            usage._ensure_schema(conn)
            target = usage._validate_target(conn, scope_key, "growth_revision", candidate_id, target_version)
            current = growth.get_candidate(conn, binding["_source_scope"], candidate_id, read_only=True)
            self_state = ((current.get("metadata") or {}).get("self_state")
                          if current and isinstance(current.get("metadata"), dict) else None)
            if (not current or current.get("revision") != revision
                    or current.get("state") not in {"trial", "retained"} or current.get("review_required")
                    or target.get("summary") != binding["summary"]
                    or not isinstance(self_state, dict) or self_state.get("visibility") != "persona"
                    or self_state.get("persona_visibility_verified") is not True
                    or self_state.get("sharing_policy") != persona_self.SHARING_POLICY
                    or self_state.get("dimension") not in persona_self._ALLOWED_DIMENSIONS):
                raise growth.GrowthStoreError("shared_summary_revision_changed")
            try:
                metadata = current["metadata"]
                growth._validate_source(conn, scope_key, metadata["source_event_id"], metadata["source_hash"])
                for source_ref in metadata.get("evidence_refs", []):
                    growth._validate_source(conn, scope_key, source_ref["event_id"], source_ref["source_hash"])
            except (KeyError, TypeError, growth.GrowthStoreError) as exc:
                raise growth.GrowthStoreError("shared_source_changed") from exc
            prior = conn.execute(f"""SELECT 1 FROM {usage._TABLE} WHERE scope_key=?
                AND target_kind='growth_revision' AND target_id=? AND target_version=?
                AND stage='prompt_assembled' AND request_id=?""",
                (scope_key, candidate_id, target_version, binding["request_id"])).fetchone()
            if prior is None:
                raise growth.GrowthStoreError("shared_context_not_assembled")
            prior_result = conn.execute(f"""SELECT outcome,basis,evidence_ref,evidence_excerpt FROM {usage._TABLE}
                WHERE scope_key=? AND target_kind='growth_revision' AND target_id=? AND target_version=?
                  AND stage='accepted_reply' AND request_id=? AND run_id=? AND turn_id=? AND receipt_id=?""",
                (scope_key, candidate_id, target_version, binding["request_id"], *receipt)).fetchone()
            expected = (outcome, basis, evidence_ref, "")
            if prior_result is not None:
                if prior_result != expected:
                    raise growth.GrowthStoreError("shared_outcome_conflict")
                duplicates += 1
                continue
            conn.execute(f"""INSERT INTO {usage._TABLE}
                (scope_key,target_kind,target_id,target_version,candidate_id,candidate_revision,
                 stage,request_id,run_id,turn_id,receipt_id,outcome,basis,evidence_ref,evidence_excerpt,created_at)
                VALUES(?, 'growth_revision', ?, ?, ?, ?, 'accepted_reply', ?, ?, ?, ?, ?, ?, ?, '', ?)""",
                (scope_key, candidate_id, target_version, candidate_id, revision,
                 binding["request_id"], *receipt, outcome, basis, evidence_ref, growth._stamp()))
            recorded += 1
            applied += int(outcome == "applied")
        for conn in connections.values():
            conn.execute(f"RELEASE {savepoint}")
    except Exception:
        for conn in connections.values():
            try:
                conn.execute(f"ROLLBACK TO {savepoint}")
                conn.execute(f"RELEASE {savepoint}")
            except sqlite3.Error:
                pass
        raise
    finally:
        for conn in connections.values():
            conn.close()
    return {"status": "ok", "recorded": recorded, "applied": applied, "duplicates": duplicates}
