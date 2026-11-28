"""Suppress one owner-authored experience and its retrieval derivatives."""

from __future__ import annotations

import re
from contextlib import closing
from pathlib import Path

import companion_learning as learning


def forget_owner_experience(root: Path, scope: dict, source_id: str, revision: int, request_id: str) -> dict:
    """Apply an explicit owner request against an exact scope and current source.

    The caller establishes owner authorization and selects the configured scope.
    This transaction covers the experience catalog and its retrieval projection.
    """
    if (not isinstance(source_id, str) or not 1 <= len(source_id) <= 120
            or type(revision) is not int or revision < 1
            or not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", request_id)):
        return {"status": "refused", "code": "invalid_request"}
    try:
        key, encoded = learning._normalize_scope(scope)
        if scope["kind"] not in {"private", "desktop"}:
            raise learning._Refused("scope_refused")
        actor = scope["conversationId"] if scope["kind"] == "private" else "owner"
        catalog = learning._catalog()
        path = catalog._database_path(root, create=False)
        if not path.is_file():
            raise learning._Refused("source_unavailable")
        with closing(catalog._connect_readwrite(path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            learning._validate_catalog_scope(conn, encoded)
            row = conn.execute("""SELECT c.candidate_id,c.revision,c.state,e.state,
                json_extract(e.event_json,'$.actor_id'),json_extract(e.event_json,'$.forget_request_id')
                FROM experience_candidates c JOIN experience_events e ON e.scope_key=c.scope_key
                  AND e.event_id=c.event_id AND e.candidate_id=c.candidate_id AND e.source_hash=c.source_hash
                WHERE c.scope_key=? AND c.event_id=?""", (key, source_id)).fetchone()
            if row is None:
                raise learning._Refused("source_unavailable")
            candidate_id, current_revision, state, event_state, source_actor, previous_request = row
            if source_actor != actor:
                raise learning._Refused("source_actor_refused")
            if state == "forgotten" and previous_request == request_id and current_revision == revision:
                return {"status": "forgotten", "idempotent": True}
            if current_revision != revision or state != "current" or event_state != "settled":
                raise learning._Refused("revision_conflict")

            # Trace both directions so the prior summaries cannot become a second recall path.
            chain = conn.execute("""WITH RECURSIVE chain(id,parent,digest) AS (
                SELECT candidate_id,supersedes_candidate_id,source_hash FROM experience_candidates
                WHERE scope_key=? AND candidate_id=?
                UNION
                SELECT c.candidate_id,c.supersedes_candidate_id,c.source_hash
                FROM experience_candidates c JOIN chain p
                ON c.candidate_id=p.parent OR c.supersedes_candidate_id=p.id OR c.source_hash=p.digest
                WHERE c.scope_key=?
            ) SELECT id,digest FROM chain LIMIT 129""", (key, candidate_id, key)).fetchall()
            if len(chain) > 128:
                raise learning._Refused("experience_history_limit")
            ids, hashes = zip(*chain)
            id_marks = ",".join("?" for _ in ids)
            hash_marks = ",".join("?" for _ in hashes)
            if conn.execute(f"""SELECT 1 FROM experience_events
                WHERE scope_key=? AND source_hash IN ({hash_marks})
                AND json_extract(event_json,'$.actor_id') IS NOT ? LIMIT 1""", (key, *hashes, actor)).fetchone():
                raise learning._Refused("source_actor_conflict")
            conn.execute(f"""UPDATE experience_events
                SET state='forgotten',event_json=json_set(event_json,'$.forget_request_id',?)
                WHERE scope_key=? AND source_hash IN ({hash_marks})""", (request_id, key, *hashes))
            conn.execute(f"""UPDATE experience_candidates SET state='forgotten'
                WHERE scope_key=? AND candidate_id IN ({id_marks})""", (key, *ids))
            conn.execute(f"""DELETE FROM experience_retrieval_projection
                WHERE scope_key=? AND candidate_id IN ({id_marks})""", (key, *ids))
            conn.execute(f"""UPDATE learning_entries SET state='forgotten'
                WHERE scope_key=? AND kind IN ('fact','slang') AND state IN ('candidate','confirmed')
                AND EXISTS (SELECT 1 FROM json_each(evidence_json)
                            WHERE json_extract(value,'$.digest') IN ({hash_marks}))""", (key, *hashes))
        return {"status": "forgotten", "idempotent": False}
    except learning._Refused as exc:
        return {"status": "refused", "code": exc.code}
