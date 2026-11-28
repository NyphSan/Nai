"""Scope-bound behavior observations and blinded prompt comparisons."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable

import companion_growth_feedback as feedback
import companion_growth_store as growth
import companion_growth_trial as trial

_REVIEWS = "companion_owner_feedback_reviews"
_OBS = "companion_owner_feedback_review_observations"
_COMPS = "companion_owner_feedback_review_comparisons"
_ASSEMBLIES = "companion_owner_feedback_review_assemblies"
_ID = re.compile(r"[0-9a-f]{32}\Z")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
_STATES = {"reviewing", "ended"}
_EVIDENCE = {"real", "replay", "no_opportunity", "undetermined"}
_POLARITY = {"positive", "negative", "neutral"}
_MAX_NOTE = 800
_ACTIVE_LOCK = threading.RLock()
_CLAIM_LOCK = threading.RLock()
_ACTIVE_COMPARISONS: set[str] = set()


def _ensure(connection: sqlite3.Connection) -> None:
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {_REVIEWS}(
        scope_key TEXT NOT NULL, feedback_id TEXT NOT NULL, feedback_revision INTEGER NOT NULL,
        review_revision INTEGER NOT NULL, state TEXT NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY(scope_key,feedback_id))""")
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {_OBS}(
        scope_key TEXT NOT NULL, feedback_id TEXT NOT NULL, observation_id TEXT NOT NULL,
        feedback_revision INTEGER NOT NULL, review_revision INTEGER NOT NULL,
        evidence_kind TEXT NOT NULL, polarity TEXT, note TEXT NOT NULL, source_json TEXT,
        created_at TEXT NOT NULL, PRIMARY KEY(scope_key,feedback_id,observation_id))""")
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {_COMPS}(
        scope_key TEXT NOT NULL, feedback_id TEXT NOT NULL, comparison_id TEXT NOT NULL,
        request_id TEXT NOT NULL, feedback_revision INTEGER NOT NULL, review_revision INTEGER NOT NULL,
        input_kind TEXT NOT NULL, input_json TEXT NOT NULL, prompt_hashes_json TEXT NOT NULL,
        assembly_json TEXT NOT NULL, model_requested TEXT NOT NULL, backend TEXT NOT NULL,
        state TEXT NOT NULL, output_a TEXT, output_b TEXT, blind_map_json TEXT NOT NULL,
        revealed INTEGER NOT NULL DEFAULT 0, preference TEXT, created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(scope_key,feedback_id,comparison_id),
        UNIQUE(scope_key,feedback_id,request_id))""")
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {_ASSEMBLIES}(
        scope_key TEXT NOT NULL, feedback_id TEXT NOT NULL, feedback_revision INTEGER NOT NULL,
        trial_run_id TEXT NOT NULL, assembly_status TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(scope_key,feedback_id,feedback_revision,trial_run_id))""")


def _db(root: str | Path, scope: dict[str, Any]):
    key, _ = growth.normalize_scope(scope)
    connection = growth.open_growth_store(root)
    _ensure(connection)
    return connection, key


def _feedback(root, scope, feedback_id):
    if not isinstance(feedback_id, str) or not _ID.fullmatch(feedback_id):
        raise growth.GrowthStoreError("feedback_id_invalid")
    item = next((row for row in feedback.list_feedback(root, scope) if row["feedback_id"] == feedback_id), None)
    if item is None:
        raise growth.GrowthStoreError("feedback_revision_conflict")
    return item


def _stamp():
    return growth._stamp()


def list_reviews(root: str | Path, scope: dict[str, Any]) -> list[dict[str, Any]]:
    """Read only; an unavailable catalog/schema stays empty and is never initialized."""
    rows = feedback.list_feedback(root, scope)
    if not rows:
        return []
    scope_key, _ = growth.normalize_scope(scope)
    catalog = growth._catalog_module()
    path = catalog._database_path(Path(root).resolve(strict=True), create=False)
    if path.is_symlink() or not path.is_file():
        return []
    connection = catalog._connect_readonly(path)
    try:
        tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        out = []
        for fb in rows:
            fid = fb["feedback_id"]
            state = (connection.execute(f"SELECT feedback_revision,review_revision,state,updated_at FROM {_REVIEWS} WHERE scope_key=? AND feedback_id=?", (scope_key, fid)).fetchone()
                     if _REVIEWS in tables else None)
            observations = []
            if _OBS in tables:
                for row in connection.execute(f"SELECT observation_id,feedback_revision,review_revision,evidence_kind,polarity,note,source_json,created_at FROM {_OBS} WHERE scope_key=? AND feedback_id=? ORDER BY created_at,observation_id", (scope_key, fid)):
                    observations.append(dict(observation_id=row[0], feedback_revision=row[1], review_revision=row[2],
                        evidence_kind=row[3], polarity=row[4], note=row[5], source=json.loads(row[6]) if row[6] else None, created_at=row[7]))
            comparisons = []
            if _COMPS in tables:
                for row in connection.execute(f"SELECT comparison_id,request_id,feedback_revision,review_revision,input_kind,input_json,prompt_hashes_json,assembly_json,model_requested,backend,state,output_a,output_b,revealed,preference,created_at,updated_at FROM {_COMPS} WHERE scope_key=? AND feedback_id=? ORDER BY created_at,comparison_id", (scope_key, fid)):
                    revealed = bool(row[13])
                    item = dict(comparison_id=row[0], request_id=row[1], feedback_revision=row[2], review_revision=row[3],
                        input_kind=row[4], input=json.loads(row[5]), prompt_hashes=json.loads(row[6]), assembly=json.loads(row[7]),
                        model_requested=row[8], backend=row[9], state=("interrupted" if row[10] == "running" and row[0] not in _ACTIVE_COMPARISONS else row[10]), revealed=revealed,
                        preference=json.loads(row[14]) if row[14] else None,
                        created_at=row[15], updated_at=row[16])
                    if row[10] == "complete":
                        item["outputs"] = {"A": row[11], "B": row[12]}
                        if revealed:
                            item["mapping"] = json.loads(connection.execute(f"SELECT blind_map_json FROM {_COMPS} WHERE scope_key=? AND feedback_id=? AND comparison_id=?", (scope_key, fid, row[0])).fetchone()[0])
                    comparisons.append(item)
            assemblies = trial.list_trial_assemblies(root, scope, fid)
            review_state = state[2] if state else "reviewing"
            out.append(dict(feedback_id=fid, feedback_revision=fb["revision"],
                review_revision=state[1] if state else 0, review_state=review_state,
                stale=bool(state and state[0] != fb["revision"]), observations=observations,
                comparisons=comparisons, assemblies=assemblies))
        return out
    finally:
        connection.close()


def review_active_count(root: str | Path | None = None) -> int:
    """Count actual compare calls executing in this process; no age-based inference."""
    with _ACTIVE_LOCK:
        return len(_ACTIVE_COMPARISONS)


def _ensure_review(connection, key, fid, feedback_revision):
    row = connection.execute(f"SELECT feedback_revision,review_revision,state FROM {_REVIEWS} WHERE scope_key=? AND feedback_id=?", (key, fid)).fetchone()
    if row is None:
        connection.execute(f"INSERT INTO {_REVIEWS} VALUES(?,?,?,?,?,?)", (key, fid, feedback_revision, 0, "reviewing", _stamp()))
        return 0, "reviewing"
    if row[0] != feedback_revision:
        raise growth.GrowthStoreError("review_stale_rebase_required")
    return row[1], row[2]


def _cas_review(connection, key, fid, expected, state):
    row = connection.execute(f"SELECT feedback_revision,review_revision,state FROM {_REVIEWS} WHERE scope_key=? AND feedback_id=?", (key, fid)).fetchone()
    actual = row[1] if row else 0
    if row and actual != expected:
        raise growth.GrowthStoreError("review_revision_conflict")
    if row and row[2] == "ended" and state != "ended":
        raise growth.GrowthStoreError("review_ended")
    next_revision = actual + 1
    connection.execute(f"INSERT INTO {_REVIEWS} VALUES(?,?,?,?,?,?) ON CONFLICT(scope_key,feedback_id) DO UPDATE SET feedback_revision=excluded.feedback_revision,review_revision=excluded.review_revision,state=excluded.state,updated_at=excluded.updated_at",
        (key, fid, row[0] if row else 0, next_revision, state, _stamp()))
    return next_revision


def observe(root: str | Path, scope: dict[str, Any], payload: dict[str, Any], source_validator: Callable | None = None) -> dict[str, Any]:
    required = {"feedback_id", "feedback_revision", "review_revision", "evidence_kind", "polarity", "note", "source"}
    if not isinstance(payload, dict) or set(payload) != required:
        raise growth.GrowthStoreError("review_payload_invalid")
    fb = _feedback(root, scope, payload["feedback_id"])
    if payload["feedback_revision"] != fb["revision"]:
        raise growth.GrowthStoreError("feedback_revision_conflict")
    kind, polarity, note, src = payload["evidence_kind"], payload["polarity"], payload["note"], payload["source"]
    if kind not in _EVIDENCE or (polarity is not None and polarity not in _POLARITY) or not isinstance(note, str) or len(note) > _MAX_NOTE:
        raise growth.GrowthStoreError("review_observation_invalid")
    if kind in {"real", "replay"} and polarity not in _POLARITY:
        raise growth.GrowthStoreError("review_observation_invalid")
    validated_source = None
    if kind == "real":
        if not isinstance(src, dict) or set(src) != {"run_id"} or not callable(source_validator):
            raise growth.GrowthStoreError("source_validator_required")
        try:
            validated_source = source_validator(src)
        except Exception as exc:
            raise growth.GrowthStoreError(str(exc) or "source_invalid") from exc
    elif kind == "replay":
        if not isinstance(src, dict) or set(src) != {"comparison_id", "side"} or src["side"] not in {"A", "B"}:
            raise growth.GrowthStoreError("comparison_source_invalid")
    elif src is not None:
        raise growth.GrowthStoreError("review_observation_invalid")
    connection, key = _db(root, scope)
    try:
        connection.execute("BEGIN IMMEDIATE")
        rev, state = _ensure_review(connection, key, fb["feedback_id"], fb["revision"])
        if state == "ended":
            raise growth.GrowthStoreError("review_ended")
        if payload["review_revision"] != rev:
            raise growth.GrowthStoreError("review_revision_conflict")
        if kind == "replay":
            comp = connection.execute(f"SELECT state,revealed,feedback_revision FROM {_COMPS} WHERE scope_key=? AND feedback_id=? AND comparison_id=?", (key, fb["feedback_id"], src["comparison_id"])).fetchone()
            if not comp or comp[0] != "complete" or not comp[1] or comp[2] != fb["revision"]:
                raise growth.GrowthStoreError("comparison_source_unavailable")
        observation_id = secrets.token_hex(16)
        next_rev = rev + 1
        connection.execute(f"INSERT INTO {_OBS} VALUES(?,?,?,?,?,?,?,?,?,?)", (key, fb["feedback_id"], observation_id, fb["revision"], next_rev, kind, polarity if kind in {"real", "replay"} else None, note.strip(), json.dumps(validated_source or src, ensure_ascii=False, sort_keys=True) if validated_source or src else None, _stamp()))
        connection.execute(f"UPDATE {_REVIEWS} SET review_revision=?,updated_at=? WHERE scope_key=? AND feedback_id=?", (next_rev, _stamp(), key, fb["feedback_id"]))
        connection.execute("COMMIT")
        return {"observation_id": observation_id, "feedback_id": fb["feedback_id"], "feedback_revision": fb["revision"], "review_revision": next_rev, "evidence_kind": kind, "polarity": polarity if kind in {"real", "replay"} else None}
    except Exception:
        if connection.in_transaction: connection.execute("ROLLBACK")
        raise
    finally: connection.close()


def revise_feedback(root, scope, payload, source_validator=None):
    """Edit the original feedback revision using its original compare-and-swap API."""
    return feedback.save_feedback(root, scope, payload, source_validator)


def finish(root, scope, payload):
    if not isinstance(payload, dict) or set(payload) != {"feedback_id", "feedback_revision", "review_revision"}:
        raise growth.GrowthStoreError("review_payload_invalid")
    fb = _feedback(root, scope, payload["feedback_id"])
    if fb["revision"] != payload["feedback_revision"]: raise growth.GrowthStoreError("feedback_revision_conflict")
    connection, key = _db(root, scope)
    try:
        connection.execute("BEGIN IMMEDIATE")
        actual, state = _ensure_review(connection, key, fb["feedback_id"], fb["revision"])
        if actual != payload["review_revision"]: raise growth.GrowthStoreError("review_revision_conflict")
        if state == "ended": raise growth.GrowthStoreError("review_ended")
        next_rev = _cas_review(connection, key, fb["feedback_id"], actual, "ended")
        connection.execute("COMMIT")
        return {"feedback_id": fb["feedback_id"], "feedback_revision": fb["revision"], "review_revision": next_rev, "review_state": "ended"}
    except Exception:
        if connection.in_transaction: connection.execute("ROLLBACK")
        raise
    finally: connection.close()


def rebase(root, scope, payload):
    """Start a fresh review against the current feedback revision, keeping prior evidence versioned."""
    if not isinstance(payload, dict) or set(payload) != {"feedback_id", "feedback_revision", "review_revision"}:
        raise growth.GrowthStoreError("review_payload_invalid")
    fb = _feedback(root, scope, payload["feedback_id"])
    if fb["revision"] != payload["feedback_revision"]:
        raise growth.GrowthStoreError("feedback_revision_conflict")
    connection, key = _db(root, scope)
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(f"SELECT feedback_revision,review_revision,state FROM {_REVIEWS} WHERE scope_key=? AND feedback_id=?", (key, fb["feedback_id"])).fetchone()
        actual = row[1] if row else 0
        if actual != payload["review_revision"]:
            raise growth.GrowthStoreError("review_revision_conflict")
        if row and row[0] == fb["revision"] and row[2] == "reviewing":
            raise growth.GrowthStoreError("review_not_stale")
        next_rev = actual + 1
        connection.execute(f"INSERT INTO {_REVIEWS} VALUES(?,?,?,?,?,?) ON CONFLICT(scope_key,feedback_id) DO UPDATE SET feedback_revision=excluded.feedback_revision,review_revision=excluded.review_revision,state='reviewing',updated_at=excluded.updated_at",
            (key, fb["feedback_id"], fb["revision"], next_rev, "reviewing", _stamp()))
        connection.execute("COMMIT")
        return {"feedback_id": fb["feedback_id"], "feedback_revision": fb["revision"], "review_revision": next_rev, "review_state": "reviewing", "preserved_prior_evidence": True}
    except Exception:
        if connection.in_transaction: connection.execute("ROLLBACK")
        raise
    finally: connection.close()


def create_comparison(root, scope, payload, runner: Callable[[dict[str, Any]], dict[str, Any]]):
    required = {"feedback_id", "feedback_revision", "review_revision", "request_id", "input_kind", "input", "history"}
    if not isinstance(payload, dict) or set(payload) != required or not callable(runner): raise growth.GrowthStoreError("comparison_payload_invalid")
    fb = _feedback(root, scope, payload["feedback_id"])
    if fb["revision"] != payload["feedback_revision"]: raise growth.GrowthStoreError("feedback_revision_conflict")
    current = payload["input"].get("current") if isinstance(payload["input"], dict) else payload["input"]
    if payload["input_kind"] != "synthetic" or not isinstance(current, str) or not current.strip() or len(current) > 1200 or not isinstance(payload["history"], list) or len(payload["history"]) > 6:
        raise growth.GrowthStoreError("comparison_input_invalid")
    try: request_id = str(__import__("uuid").UUID(payload["request_id"]))
    except (ValueError, TypeError, AttributeError) as exc: raise growth.GrowthStoreError("request_id_invalid") from exc
    _CLAIM_LOCK.acquire()
    try:
        connection, key = _db(root, scope)
    except Exception:
        _CLAIM_LOCK.release()
        raise
    comparison_id = secrets.token_hex(16)
    resume_existing = None
    try:
        connection.execute("BEGIN IMMEDIATE")
        rev, state = _ensure_review(connection, key, fb["feedback_id"], fb["revision"])
        if state == "ended": raise growth.GrowthStoreError("review_ended")
        requested_input_json = json.dumps({"current": current, "history": payload["history"]}, ensure_ascii=False, sort_keys=True)
        existing = connection.execute(f"SELECT comparison_id,state,blind_map_json,output_a,output_b,updated_at,feedback_revision,input_json,prompt_hashes_json,model_requested FROM {_COMPS} WHERE scope_key=? AND feedback_id=? AND request_id=?", (key, fb["feedback_id"], request_id)).fetchone()
        if existing:
            if existing[6] != fb["revision"] or existing[7] != requested_input_json:
                raise growth.GrowthStoreError("request_id_conflict")
            next_rev = rev
            if existing[1] == "complete":
                connection.execute("COMMIT")
                return {"comparison_id": existing[0], "state": existing[1], "deduplicated": True, "review_revision": rev}
            if existing[1] == "running":
                with _ACTIVE_LOCK:
                    process_active = existing[0] in _ACTIVE_COMPARISONS
                if process_active:
                    connection.execute("COMMIT")
                    return {"comparison_id": existing[0], "state": "running", "deduplicated": True, "review_revision": rev}
                connection.execute(f"UPDATE {_COMPS} SET state='partial' WHERE scope_key=? AND feedback_id=? AND comparison_id=?", (key, fb["feedback_id"], existing[0]))
            if existing[1] in {"failed", "partial", "running"}:
                comparison_id = existing[0]
                blind_map = json.loads(existing[2])
                resume_existing = {"base": existing[3] if blind_map.get("A") == "base" else existing[4],
                                   "trial": existing[3] if blind_map.get("A") == "trial" else existing[4]}
                connection.execute(f"UPDATE {_COMPS} SET state='running',updated_at=? WHERE scope_key=? AND feedback_id=? AND comparison_id=?", (_stamp(), key, fb["feedback_id"], comparison_id))
                connection.execute("COMMIT")
            else:
                connection.execute("COMMIT")
                return {"comparison_id": existing[0], "state": existing[1], "deduplicated": True, "review_revision": rev}
        else:
            if payload["review_revision"] != rev: raise growth.GrowthStoreError("review_revision_conflict")
            blind_map = ({"A": "trial", "B": "base"} if secrets.randbelow(2)
                         else {"A": "base", "B": "trial"})
            input_json = requested_input_json
            stamp = _stamp()
            next_rev = _cas_review(connection, key, fb["feedback_id"], rev, "reviewing")
            connection.execute(f"INSERT INTO {_COMPS}(scope_key,feedback_id,comparison_id,request_id,feedback_revision,review_revision,input_kind,input_json,prompt_hashes_json,assembly_json,model_requested,backend,state,blind_map_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, fb["feedback_id"], comparison_id, request_id, fb["revision"], next_rev, "synthetic", input_json, "{}", "{}", "gpt-6.1-sol/low", "unknown", "running", json.dumps(blind_map), stamp, stamp))
            connection.execute("COMMIT")
        with _ACTIVE_LOCK:
            _ACTIVE_COMPARISONS.add(comparison_id)
    except Exception:
        if connection.in_transaction: connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
        _CLAIM_LOCK.release()
    # Model calls happen only from this explicit POST, outside the catalog write lock.
    try:
        def save_half(model_side, output, metadata):
            if model_side not in {"base", "trial"} or not isinstance(output, str) or not isinstance(metadata, dict):
                raise growth.GrowthStoreError("comparison_half_invalid")
            side = next(side for side, model_name in blind_map.items() if model_name == model_side)
            connection, key = _db(root, scope)
            try:
                connection.execute("BEGIN IMMEDIATE")
                columns = {"A": "output_a", "B": "output_b"}
                prior = connection.execute(f"SELECT prompt_hashes_json,assembly_json FROM {_COMPS} WHERE scope_key=? AND feedback_id=? AND comparison_id=?", (key, fb["feedback_id"], comparison_id)).fetchone()
                hashes = json.loads(prior[0]) if prior and prior[0] else {}
                hashes.update(metadata.get("prompt_hashes", {}))
                assembly = json.loads(prior[1]) if prior and prior[1] else {}
                assembly.update(metadata.get("assembly", {}))
                connection.execute(f"UPDATE {_COMPS} SET {columns[side]}=?,prompt_hashes_json=?,assembly_json=?,model_requested=?,backend=?,updated_at=? WHERE scope_key=? AND feedback_id=? AND comparison_id=? AND state='running' AND {columns[side]} IS NULL",
                    (output, json.dumps(hashes, sort_keys=True), json.dumps(assembly, ensure_ascii=False, sort_keys=True), str(metadata.get("model_requested", "gpt-6.1-sol/low")), str(metadata.get("backend", "unknown")), _stamp(), key, fb["feedback_id"], comparison_id))
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction: connection.execute("ROLLBACK")
                raise
            finally: connection.close()
        result = runner({"feedback": fb, "current": current, "history": payload["history"], "scope": scope, "save_half": save_half, "existing_outputs": resume_existing or {}, "existing_prompt_hashes": json.loads(existing[8]) if existing else {}, "existing_model_requested": existing[9] if existing else None})
        if not isinstance(result, dict) or set(result) != {"outputs", "prompt_hashes", "assembly", "model_requested", "backend"} or not isinstance(result["outputs"], dict) or set(result["outputs"]) != {"base", "trial"}:
            raise growth.GrowthStoreError("comparison_runner_invalid")
        mapped = {side: result["outputs"][model] for side, model in blind_map.items()}
        connection, key = _db(root, scope)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(f"UPDATE {_COMPS} SET prompt_hashes_json=?,assembly_json=?,model_requested=?,backend=?,state='complete',output_a=?,output_b=?,updated_at=? WHERE scope_key=? AND feedback_id=? AND comparison_id=? AND state='running'",
                (json.dumps(result["prompt_hashes"], sort_keys=True), json.dumps(result["assembly"], ensure_ascii=False, sort_keys=True), str(result["model_requested"]), str(result["backend"]), mapped["A"], mapped["B"], _stamp(), key, fb["feedback_id"], comparison_id))
            connection.execute("COMMIT")
        finally: connection.close()
        return {"comparison_id": comparison_id, "state": "complete", "deduplicated": False, "review_revision": next_rev, "outputs": mapped, "revealed": False}
    except Exception as exc:
        connection, key = _db(root, scope)
        try:
            connection.execute(f"UPDATE {_COMPS} SET state=CASE WHEN output_a IS NOT NULL OR output_b IS NOT NULL THEN 'partial' ELSE 'failed' END,updated_at=? WHERE scope_key=? AND feedback_id=? AND comparison_id=? AND state='running'", (_stamp(), key, fb["feedback_id"], comparison_id))
        finally: connection.close()
        if isinstance(exc, growth.GrowthStoreError): raise
        raise growth.GrowthStoreError("comparison_failed") from exc
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_COMPARISONS.discard(comparison_id)


def reveal(root, scope, payload):
    if not isinstance(payload, dict) or set(payload) != {"feedback_id", "feedback_revision", "review_revision", "comparison_id"}: raise growth.GrowthStoreError("comparison_payload_invalid")
    fb = _feedback(root, scope, payload["feedback_id"])
    if fb["revision"] != payload["feedback_revision"]: raise growth.GrowthStoreError("feedback_revision_conflict")
    connection, key = _db(root, scope)
    try:
        connection.execute("BEGIN IMMEDIATE")
        rev, state = _ensure_review(connection, key, fb["feedback_id"], fb["revision"])
        if state == "ended": raise growth.GrowthStoreError("review_ended")
        if payload["review_revision"] != rev: raise growth.GrowthStoreError("review_revision_conflict")
        row = connection.execute(f"SELECT blind_map_json,state,revealed FROM {_COMPS} WHERE scope_key=? AND feedback_id=? AND comparison_id=?", (key, fb["feedback_id"], payload["comparison_id"])).fetchone()
        if not row or row[1] != "complete": raise growth.GrowthStoreError("comparison_unavailable")
        if not row[2]:
            next_rev = _cas_review(connection, key, fb["feedback_id"], rev, "reviewing")
            connection.execute(f"UPDATE {_COMPS} SET revealed=1,updated_at=? WHERE scope_key=? AND feedback_id=? AND comparison_id=?", (_stamp(), key, fb["feedback_id"], payload["comparison_id"]))
        else: next_rev = rev
        connection.execute("COMMIT")
        return {"comparison_id": payload["comparison_id"], "mapping": json.loads(row[0]), "revealed": True, "review_revision": next_rev}
    except Exception:
        if connection.in_transaction: connection.execute("ROLLBACK")
        raise
    finally: connection.close()


def evaluate(root, scope, payload):
    if not isinstance(payload, dict) or set(payload) != {"feedback_id", "feedback_revision", "review_revision", "comparison_id", "preference", "note"}: raise growth.GrowthStoreError("comparison_payload_invalid")
    if payload["preference"] not in {"A", "B", "tie", "neither"} or not isinstance(payload["note"], str) or len(payload["note"]) > _MAX_NOTE: raise growth.GrowthStoreError("comparison_evaluation_invalid")
    fb = _feedback(root, scope, payload["feedback_id"])
    if fb["revision"] != payload["feedback_revision"]: raise growth.GrowthStoreError("feedback_revision_conflict")
    connection, key = _db(root, scope)
    try:
        connection.execute("BEGIN IMMEDIATE")
        rev, state = _ensure_review(connection, key, fb["feedback_id"], fb["revision"])
        if state == "ended": raise growth.GrowthStoreError("review_ended")
        if payload["review_revision"] != rev: raise growth.GrowthStoreError("review_revision_conflict")
        cur = connection.execute(f"SELECT revealed,state,preference FROM {_COMPS} WHERE scope_key=? AND feedback_id=? AND comparison_id=?", (key, fb["feedback_id"], payload["comparison_id"])).fetchone()
        if not cur or cur[1] != "complete": raise growth.GrowthStoreError("comparison_unavailable")
        if cur[2] is not None: raise growth.GrowthStoreError("comparison_already_evaluated")
        next_rev = _cas_review(connection, key, fb["feedback_id"], rev, "reviewing")
        connection.execute(f"UPDATE {_COMPS} SET preference=?,updated_at=? WHERE scope_key=? AND feedback_id=? AND comparison_id=?", (json.dumps({"choice": payload["preference"], "note": payload["note"].strip(), "blind": not bool(cur[0])}, ensure_ascii=False), _stamp(), key, fb["feedback_id"], payload["comparison_id"]))
        connection.execute("COMMIT")
        return {"comparison_id": payload["comparison_id"], "review_revision": next_rev, "preference": payload["preference"], "owner_selected": True, "blind": not bool(cur[0])}
    except Exception:
        if connection.in_transaction: connection.execute("ROLLBACK")
        raise
    finally: connection.close()

