"""Authenticated, versioned growth review on an already bound route."""
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys


def _basis(conn, key, row):
    meta = row.get("metadata", {})
    refs = [{"event_id": meta.get("source_event_id"), "source_hash": meta.get("source_hash")}]
    refs.extend(meta.get("evidence_refs", []))
    sources=[]
    for ref in refs[:6]:
        stored=conn.execute("SELECT state,event_json FROM experience_events WHERE scope_key=? AND event_id=? AND source_hash=?",
                            (key,ref["event_id"],ref["source_hash"])).fetchone()
        source={"id":ref["event_id"],"status":"unavailable"}
        if stored and stored[0]!="forgotten":
            event=json.loads(stored[1]);text=event.get("facts")
            if isinstance(text,str) and text.strip():
                source.update(status="available", excerpt=text[:160], at=event.get("occurred_at"))
        sources.append(source)
    versions=conn.execute("""SELECT revision,action,actor,snapshot_json,created_at FROM growth_revisions
        WHERE scope_key=? AND candidate_id=? ORDER BY revision DESC LIMIT 2""",(key,row["candidate_id"])).fetchall()
    history=[]
    for revision,action,actor,snapshot,ts in versions:
        entry={"revision":revision,"action":action,"actor":actor,"at":ts}
        if action=="modify" or any(item["action"]=="modify" for item in history):
            entry["summary"]=json.loads(snapshot).get("summary", "")[:240]
        history.append(entry)
    return {"sources":sources,"history":history}


def grow(project, root, scope, payload=None):
    runtime = str(Path(project) / "tools/companion-runtime")
    if runtime not in sys.path:
        sys.path.insert(0, runtime)
    import companion_growth_store as store
    import companion_memory_catalog as catalog

    try:
        if payload is None:
            database = catalog._database_path(Path(root), create=False)
            if not database.is_file():
                return 200, {"items": [], "status": "empty"}
            with closing(catalog._connect_readonly(database)) as conn:
                scope_key, _ = store.normalize_scope(scope)
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='growth_candidates'").fetchone() is None:
                    return 200, {"items": [], "status": "empty"}
                rows = store.list_candidates(conn, scope, limit=40, read_only=True)
                fields = ("candidate_id", "revision", "summary", "kind", "state", "protected", "commitment",
                          "mention_count", "use_count", "review_required", "trial_deadline", "recallable",
                          "decay_weight", "recall_threshold", "metadata", "applicability")
                items=[{**{key: row[key] for key in fields}, **_basis(conn,scope_key,row)} for row in rows]
            return 200, {"status": "ok", "items":items}
        if not isinstance(payload, dict) or set(payload) - {"candidate_id", "revision", "action", "summary", "trigger_terms"}:
            return 400, {"error": "invalid_request"}
        action, cid, revision = payload.get("action"), payload.get("candidate_id"), payload.get("revision")
        if not re.fullmatch(r"[0-9a-f]{32}", cid if isinstance(cid, str) else "") or type(revision) is not int or revision < 1:
            return 400, {"error": "invalid_request"}
        if action not in {"retain", "reject", "modify", "withdraw", "protect", "unprotect", "trial", "delete"}:
            return 400, {"error": "invalid_request"}
        with closing(store.open_growth_store(root)) as conn:
            if action in {"protect", "unprotect"}:
                result = store.authorize_protection(conn, scope, cid, expected_revision=revision, actor="master",
                                                     authorized=action == "protect")
            else:
                replacement = None
                if action == "modify":
                    item = store.get_candidate(conn, scope, cid)
                    terms = payload.get("trigger_terms")
                    summary = payload.get("summary")
                    if item is None or not isinstance(summary, str) or not summary.strip() or len(summary) > 240:
                        return 400, {"error": "invalid_revision"}
                    if item["kind"] == "acquired_self":
                        if "trigger_terms" in payload:
                            return 400, {"error": "acquired_self_correction_shape_invalid"}
                        replacement = {"summary": summary.strip()}
                    else:
                        if (not isinstance(terms, list) or len(terms) > 4
                                or any(not isinstance(term, str) or not 2 <= len(term.strip()) <= 32 for term in terms)):
                            return 400, {"error": "invalid_revision"}
                        applicability = {**item["applicability"], "trigger_terms": list(dict.fromkeys(term.strip() for term in terms))}
                        applicability.pop("trial_marker", None)
                        replacement = {"summary": summary.strip(), "applicability": applicability}
                result = store.review_candidate(conn, scope, cid, expected_revision=revision, actor="master",
                                                action=action, replacement=replacement)
        return 200, result
    except store.GrowthStoreError as exc:
        return (409 if str(exc) == "revision_conflict" else 400), {"error": str(exc)}
    except (OSError, sqlite3.Error, ValueError):
        return 503, {"error": "growth_unavailable"}
