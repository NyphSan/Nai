"""Narrow bridge between the QQ worker ledger and the existing growth catalog."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import quote as urlquote

import companion_growth_store as growth
import companion_learning_usage as usage
import companion_learning as learning


_PLUGIN_REF = re.compile(r"[a-z][a-z0-9-]{0,39}@[A-Za-z0-9._-]{1,20}\Z")
PERSONA_SELF_SHARING_POLICY = "nai-derived-self-v1"
_PERSONA_DIRECT_PRIVATE_REFERENCE = re.compile(
    r"(?:https?://|\b[a-f0-9]{32,64}\b|\bchat:-?\d+\b|\bS[1-6]\b|(?<![A-Za-z])master(?![A-Za-z])|主人|群友|同事|我的朋友|我的家人|某位朋友|某个朋友)", re.IGNORECASE)
_INTERNAL_INTEREST = re.compile(
    r"我(?!(?:不|没|并不|不太))[^。！？!?\n]{0,28}(?:好奇|感兴趣|在意|想弄明白|想了解|想继续查)"
    r"|(?:还想|想)(?:再|继续)?(?:找|查|弄清|弄明白|了解|看看|追|读|听)"
    r"|值得(?:再|继续)?(?:查|看|读|听|了解)"
    r"|\bI\s+(?:am\s+)?(?:curious|interested|care about)\b", re.I)
_NEGATED_INTERNAL_INTEREST = re.compile(r"(?:我)?(?:并不|不太|没|没有|不想)[^。！？!?\n]{0,12}(?:好奇|感兴趣|在意|想(?:再|继续|查|了解|弄明白))")
_REPORTED_INTERNAL_INTEREST = re.compile(
    r"(?:他说|她说|同事(?:说|提到|觉得|想)|朋友(?:说|提到|觉得|想)|主人(?:说|提到|觉得|想)|"
    r"别人(?:说|提到|觉得|想)|群友(?:说|提到|觉得|想)|对方(?:说|提到|觉得|想))"
    r"[^。！？!?\n]{0,24}(?:好奇|感兴趣|在意|想|要查)")
_INTERNAL_QUESTION = re.compile(
    r"(?:还不清楚|尚不清楚|仍不知道|还不知道|未解|没弄明白|想知道|想弄明白|想了解|为什么|为何|"
    r"怎么[^。！？!?\n]{0,24}(?:形成|弯成|产生|出现|发生|回事)|why|how|what|unknown|unresolved)", re.I)


def _canonical(value: Any) -> str:
    if isinstance(value, list):
        return "[" + ",".join(_canonical(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(key, ensure_ascii=False) + ":" + _canonical(value[key])
                             for key in sorted(value)) + "}"
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _safe_readonly_sqlite(path: Path) -> sqlite3.Connection:
    """Open an existing regular SQLite file without following a final symlink."""
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("source_ledger_unavailable")
        uri = "file:" + urlquote(path.as_posix(), safe="/:\\") + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None)
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection
    except (OSError, sqlite3.Error) as exc:
        raise ValueError("source_ledger_unavailable") from exc


def _episode_scope(scope: dict[str, Any]) -> str:
    if (not isinstance(scope, dict) or scope.get("kind") not in {"private", "group"}
            or any(not isinstance(scope.get(key), str) or not scope[key]
                   for key in ("sessionId", "conversationId", "botId"))):
        raise ValueError("source_scope_invalid")
    return f"{scope['kind']}:{scope['sessionId']}:{scope['conversationId']}:{scope['botId']}"


def _ledger_path(root: str | Path, scope: dict[str, Any]) -> tuple[Path, str | None]:
    """Resolve only the fixed ledger for this exact private/group scope."""
    runtime = Path(root).resolve(strict=True)
    if not runtime.is_dir():
        raise ValueError("source_root_invalid")
    episode_scope = _episode_scope(scope)
    state = runtime / ("qq-worker-state" if scope["kind"] == "private" else "qq-group-worker-state")
    if state.is_symlink() or not state.is_dir():
        raise ValueError("source_ledger_unavailable")
    if scope["kind"] == "private":
        ledger = state / "accepted-ledger.sqlite"
        if ledger.is_symlink() or not ledger.is_file():
            raise ValueError("source_ledger_unavailable")
        return ledger, None

    identity_file = state / "identity.json"
    if identity_file.is_symlink() or not identity_file.is_file() or identity_file.stat().st_size > 4096:
        raise ValueError("source_identity_invalid")
    try:
        identity_record = json.loads(identity_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("source_identity_invalid") from exc
    session, group, bot = scope["sessionId"], scope["conversationId"], scope["botId"]
    if (identity_record.get("role") != "qq_group_worker" or identity_record.get("session_id") != session
            or identity_record.get("group_id") != group or identity_record.get("bot_qq") != bot
            or identity_record.get("identity") != hashlib.sha256(
                json.dumps({"sessionId": session, "groupId": group, "botId": bot,
                            "accountId": bot}, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()):
        raise ValueError("source_identity_invalid")
    identity = identity_record["identity"]
    ledger = state / f"terminal-{identity}.sqlite"
    if ledger.is_symlink() or not ledger.is_file():
        raise ValueError("source_ledger_unavailable")
    return ledger, identity


def _internal_decision_proof(runtime: Path, ledger: sqlite3.Connection, scope: dict[str, Any],
                             event: dict[str, Any], episode_scope: str, key: str,
                             evidence_role: str, quote: str, group_identity: str | None) -> dict[str, Any]:
    """Validate one same-turn accepted brain decision without retaining hidden reasoning."""
    if event.get("outcome") not in {"accepted", "silent"}:
        return {"status": "unverified"}
    if scope["kind"] == "private":
        state = runtime / "qq-worker-state"
        events = state / "events"
        job_path = events / f"{key}.json"
        if (state.is_symlink() or events.is_symlink() or not events.is_dir() or job_path.is_symlink()
                or not job_path.is_file() or job_path.stat().st_size > 262144):
            return {"status": "unverified"}
        job = json.loads(job_path.read_text(encoding="utf-8"))
    else:
        row = ledger.execute("SELECT job_json FROM terminal_events WHERE key=?", (key,)).fetchone()
        if row is None or not isinstance(row[0], str) or len(row[0]) > 262144:
            return {"status": "unverified"}
        job = json.loads(row[0])
    run_id = job.get("agent_run_id")
    if (job.get("key") != key or job.get("input_sha256", job.get("input_hash")) != event.get("source_hash")
            or job.get("status") != event.get("outcome") or job.get("agent_task_ref") != key
            or job.get("actor_protocol") != 2 or job.get("turn_closed") is not True
            or not isinstance(run_id, str) or not run_id or job.get("session_id") != scope["sessionId"]
            or scope["kind"] == "private" and job.get("status") not in {"accepted", "silent"}
            or scope["kind"] == "group" and (job.get("identity") != group_identity
                or job.get("group_id") != scope["conversationId"] or job.get("bot_qq") != scope["botId"])):
        return {"status": "unverified"}
    actions = job.get("actor_actions")
    if not isinstance(actions, list):
        return {"status": "unverified"}
    names = {row[0] for row in ledger.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"nai_brain_outcomes", "visible_agent_actions"}.issubset(names):
        return {"status": "unverified"}
    channel = scope["kind"]
    expected_source = "qq_private" if channel == "private" else "qq_group"
    brain_scope = (channel, scope["sessionId"], scope["conversationId"])
    for action in actions:
        if not isinstance(action, dict):
            continue
        kind, status, action_id = action.get("kind"), action.get("status"), action.get("action_id")
        if not ((kind == "reply" and status == "accepted") or (kind == "close" and status == "silent")
                or (kind == "task" and status == "accepted")):
            continue
        if not isinstance(action_id, str) or not re.fullmatch(r"act_[a-f0-9]{64}", action_id):
            continue
        visible = ledger.execute("""SELECT source,task_ref,run_id,kind,status,turn_closed FROM visible_agent_actions
            WHERE action_id=?""", (action_id,)).fetchone()
        if (visible is None or visible[0] != expected_source or visible[1] != key or visible[2] != run_id
                or visible[3] != kind or visible[4] != status or int(visible[5]) != 1):
            continue
        brain = ledger.execute("""SELECT decision_json,action,outcome_json,payload_sha256 FROM nai_brain_outcomes
            WHERE channel=? AND session_id=? AND conversation_id=? AND action_id=?""",
            (*brain_scope, action_id)).fetchone()
        if brain is None:
            continue
        try:
            decision_json, decision_action, outcome_json, digest = brain
            decision, outcome = json.loads(decision_json), json.loads(outcome_json)
            expected_action = "silent" if kind == "close" else "task" if kind == "task" else "reply"
            if (decision_action != expected_action or outcome.get("status") != status
                    or action.get("status") != status or not isinstance(decision.get("basis_source_ids"), list)
                    or key not in decision["basis_source_ids"]
                    or hashlib.sha256(_canonical([{"channel": channel, "session_id": scope["sessionId"],
                        "conversation_id": scope["conversationId"]}, decision_json, decision_action,
                        outcome_json]).encode("utf-8")).hexdigest() != digest):
                continue
            allowed = [value for value in (decision.get("attention"), decision.get("stance"))
                       if isinstance(value, str) and quote in value]
            if not allowed:
                continue
            if evidence_role == "interest_basis" and not any(
                    _INTERNAL_INTEREST.search(value) and not _NEGATED_INTERNAL_INTEREST.search(value)
                    and not _REPORTED_INTERNAL_INTEREST.search(value) for value in allowed):
                continue
            if evidence_role == "question_basis" and not any(_INTERNAL_QUESTION.search(value) for value in allowed):
                continue
            return {"status": "ok", "evidence_origin": "internal_decision", "proof_ref": action_id}
        except (TypeError, ValueError, KeyError, json.JSONDecodeError):
            continue
    return {"status": "unverified"}


def verify_question_quote(root: str | Path, scope: dict[str, Any], event_id: str,
                          source_hash: str, evidence_role: str, quote: str) -> dict[str, Any]:
    """Verify a question quote against the exact registered event and accepted same-scope ledger.

    `question_basis` must be an exact substring of the canonical user's source message.
    `interest_basis` must be an exact substring of an assistant reply with a real accepted receipt,
    bound to that exact event hash, sender, and conversation scope.
    """
    if (evidence_role not in {"interest_basis", "question_basis"} or not isinstance(quote, str)
            or not quote.strip() or len(quote) > 220 or not isinstance(event_id, str)
            or not re.fullmatch(r"chat:(?:0|[1-9]\d*|-[1-9]\d*)", event_id)
            or not isinstance(source_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", source_hash)):
        return {"status": "unverified"}
    catalog = ledger = None
    try:
        scope_key, scope_json = growth.normalize_scope(scope)
        episode_scope = _episode_scope(scope)
        catalog = growth.open_growth_store(root)
        learning._validate_catalog_scope(catalog, scope_json)
        event = growth._validate_source(catalog, scope_key, event_id, source_hash)
        if (event.get("event_kind") != "chat" or event.get("outcome") not in {"accepted", "silent"}
                or event.get("source_hash") != source_hash or not isinstance(event.get("actor_id"), str)
                or not isinstance(event.get("occurred_at"), str)):
            return {"status": "unverified"}
        numeric = int(event_id[5:])
        magnitude = abs(numeric)
        digits = "0" if magnitude == 0 else ""
        alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
        while magnitude:
            magnitude, remainder = divmod(magnitude, 36)
            digits = alphabet[remainder] + digits
        key = ("n" if numeric < 0 else "p") + digits
        ledger_path, group_identity = _ledger_path(root, scope)
        ledger = _safe_readonly_sqlite(ledger_path)
        tables = {row[0] for row in ledger.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        user_digest = hashlib.sha256(f"{episode_scope}\0{key}\0{source_hash}".encode("utf-8")).hexdigest()
        original = ledger.execute("""SELECT content,sender_id,source_at,source_digest,role FROM conversation_records
            WHERE scope_key=? AND source_id=?""", (episode_scope, key)).fetchone()
        if (original is None or original[4] != "user" or original[1] != event["actor_id"]
                or original[2] != event["occurred_at"] or original[3] != user_digest
                or not isinstance(original[0], str)):
            return {"status": "unverified"}
        if scope["kind"] == "private":
            if not {"ledger_meta", "accepted_events"}.issubset(tables):
                return {"status": "unverified"}
            meta = dict(ledger.execute("SELECT key,value FROM ledger_meta WHERE key IN ('role','thread_id')"))
            accepted = ledger.execute("SELECT input_sha256,thread_id FROM accepted_events WHERE key=?", (key,)).fetchone()
            if (meta.get("role") != "qq_private_worker" or meta.get("thread_id") != scope["sessionId"]
                    or accepted is None or accepted[0] != source_hash or accepted[1] != scope["sessionId"]):
                return {"status": "unverified"}
        else:
            if not {"terminal_meta", "terminal_events"}.issubset(tables):
                return {"status": "unverified"}
            meta = ledger.execute("SELECT value FROM terminal_meta WHERE key='identity'").fetchone()
            accepted = ledger.execute("SELECT input_hash,status,job_json FROM terminal_events WHERE key=?", (key,)).fetchone()
            if meta is None or meta[0] != group_identity or accepted is None or accepted[0] != source_hash or accepted[1] != event["outcome"]:
                return {"status": "unverified"}
            job = json.loads(accepted[2])
            if (job.get("identity") != group_identity or job.get("session_id") != scope["sessionId"]
                    or job.get("group_id") != scope["conversationId"] or job.get("bot_qq") != scope["botId"]
                    or job.get("input_sha256") != source_hash or job.get("status") != event["outcome"]):
                return {"status": "unverified"}
        if evidence_role == "question_basis" and quote in original[0]:
            return {"status": "ok", "evidence_origin": "user_source"}
        prefix = f"reply:{key}:"
        replies = ledger.execute("""SELECT source_id,content,sender_id,source_digest,receipt_json FROM conversation_records
            WHERE scope_key=? AND role='assistant' AND source_id LIKE ?""", (episode_scope, prefix + "%")).fetchall()
        for source_id, content, sender, stored_digest, receipt_json in (replies if evidence_role == "interest_basis"
                                                                        and event["outcome"] == "accepted" else []):
            suffix = source_id[len(prefix):]
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", suffix):
                continue
            try:
                receipt = json.loads(receipt_json or "{}")
            except json.JSONDecodeError:
                continue
            receipt_id = receipt.get("receiptId")
            if (receipt.get("status") != "accepted" or not isinstance(receipt_id, str) or not receipt_id
                    or sender != scope["botId"] or not isinstance(content, str) or quote not in content):
                continue
            reply_digest = hashlib.sha256(
                f"{episode_scope}\0{source_id}\0{source_hash}:reply:{receipt_id}:{suffix}".encode("utf-8")).hexdigest()
            if stored_digest == reply_digest:
                return {"status": "ok", "evidence_origin": "accepted_reply", "canonical_response": content,
                        "reply_source_id": source_id, "receipt_id": receipt_id}
        runtime = Path(root).resolve(strict=True)
        return _internal_decision_proof(runtime, ledger, scope, event, episode_scope, key,
                                        evidence_role, quote, group_identity)
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError, json.JSONDecodeError):
        return {"status": "unverified"}
    finally:
        if ledger is not None:
            ledger.close()
        if catalog is not None:
            catalog.close()


def verify_source(conn, scope_key, source):
    event = growth._validate_source(conn, scope_key, source["event_id"], source["source_hash"])
    if (event.get("actor_id") != source["actor_id"] or event.get("occurred_at") != source["occurred_at"]
            or event.get("event_kind") != source["event_kind"] or event.get("outcome")!=source.get("outcome") or not source["facts"]
            or not event.get("facts", "").startswith(source["facts"])):
        raise growth.GrowthStoreError("source_mismatch")
    # Cross-scope visibility is intentionally unavailable until the canonical
    # event contract supplies a verified public-source proof.
    return event


def _propose(root, conn, scope, scope_key, payload):
    actor, proposal = payload["actor"], payload["proposal"]
    if (proposal.get("status") != "ok" or proposal.get("episode_id") != payload["episodeId"]
            or proposal.get("actor") != {"id": actor}
            or proposal.get("scope") != {"kind": scope["kind"], "id": scope["conversationId"]}):
        raise growth.GrowthStoreError("proposal_mismatch")
    sources = {row["event_id"]: row for row in payload["sources"]}
    for source in sources.values():
        verify_source(conn, scope_key, source)
        if source["actor_id"] != actor:
            raise growth.GrowthStoreError("actor_mismatch")
    is_conversation = payload["kind"] == "chat"
    receipts = []
    candidates = proposal["candidates"]
    questions = proposal.get("questions", [])
    self_changes = proposal.get("self_changes", [])
    if (not isinstance(candidates, list) or len(candidates) > 2
            or not isinstance(questions, list) or len(questions) > 2
            or not isinstance(self_changes, list) or len(self_changes) > 2
            or not candidates and not questions and not self_changes):
        raise growth.GrowthStoreError("candidates_invalid")
    for candidate in candidates:
        evidence = candidate["evidence"]
        refs = []
        quotes = []
        for item in evidence:
            source = sources.get(item["ref"])
            quote = item["quote"]
            if source is None or not isinstance(quote, str) or not quote.strip() or quote not in source["facts"]:
                raise growth.GrowthStoreError("candidate_source_mismatch")
            refs.append({"event_id": source["event_id"], "source_hash": source["source_hash"]})
            quotes.append(quote)
        if len({ref["event_id"] for ref in refs}) < (2 if is_conversation else 1):
            raise growth.GrowthStoreError("candidate_source_mismatch")
        kind, summary = candidate["kind"], candidate["statement"]
        if kind not in {"memory", "habit", "feeling"} or not isinstance(summary, str) or len(summary) > 240:
            raise growth.GrowthStoreError("candidate_invalid")
        if payload["kind"] in {"explicit_correction", "commitment"} and kind != "memory":
            raise growth.GrowthStoreError("candidate_invalid")
        terms = list(dict.fromkeys(term for term in candidate.get("trigger_terms", [])
                                  if isinstance(term, str) and 2 <= len(term) <= 32
                                  and any(term in quote for quote in quotes)))[:4]
        marker = candidate.get("adoption_marker")
        marker = (marker if isinstance(marker, str) and 2 <= len(marker) <= 32
                  and any(marker in quote for quote in quotes) else None)
        applicability = {"speaker_ids": [actor], "scenes": [scope["kind"]], "trigger_terms": terms}
        if marker:
            applicability["trial_marker"] = marker
        base = max((sources[ref["event_id"]] for ref in refs), key=lambda row: row["occurred_at"])
        plugin = base.get("sourcePlugin")
        commitment=payload["kind"] == "commitment"
        source_events=[sources[ref["event_id"]] for ref in refs]
        stored_kind="topic" if is_conversation and kind=="memory" else kind
        start_trial=bool(is_conversation and stored_kind in {"topic","habit"} and terms and actor!="nai"
                         and growth._topic_trial_sources_allowed(source_events,commitment))
        receipts.append(growth.propose_candidate(
            conn, scope, source_event_id=base["event_id"], source_hash=base["source_hash"],
            summary=summary, kind=stored_kind, applicability=applicability, actor_id=actor,
            source_plugin=plugin if isinstance(plugin, str) and _PLUGIN_REF.fullmatch(plugin) else None,
            start_trial=start_trial,commitment=commitment,
            evidence_refs=[ref for ref in refs if ref["event_id"]!=base["event_id"]],reflection_kind=kind))
    question_results = []
    if questions:
        import companion_own_questions as own_questions
        for question in questions:
            try:
                question_results.append(own_questions.offer(root, scope, question))
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                question_results.append({"status": "unavailable", "error_code": str(exc)[:80]})
    self_results = []
    if self_changes:
        if not growth.SELF_GROWTH_RELEASED:
            self_results = [{"status": "unavailable", "error_code": "acquired_self_not_released"}
                            for _ in self_changes]
        else:
            from companion_growth_reflection import _read_public_character
            public_character = _read_public_character()
            supplied_role_hash = proposal.get("role_card_sha256")
            role_hash_ok = (public_character is not None
                            and isinstance(supplied_role_hash, str)
                            and supplied_role_hash == public_character["sha256"])
            context = proposal.get("self_context", [])
            if not isinstance(context, list) or len(context) > 3:
                raise growth.GrowthStoreError("self_context_unverified")
            for change in self_changes:
                refs = []
                source_events = []
                seen = set()
                for item in change.get("evidence", []):
                    source = sources.get(item.get("ref")) if isinstance(item, dict) else None
                    quote = item.get("quote") if isinstance(item, dict) else None
                    if (source is None or not isinstance(quote, str) or not quote.strip()
                            or quote not in source["facts"] or source["event_id"] in seen):
                        raise growth.GrowthStoreError("self_change_source_mismatch")
                    event = verify_source(conn, scope_key, source)
                    refs.append({"event_id": source["event_id"], "source_hash": source["source_hash"]})
                    source_events.append((source, event))
                    seen.add(source["event_id"])
                if not refs:
                    raise growth.GrowthStoreError("self_change_source_missing")
                if not role_hash_ok:
                    self_results.append({"status": "unavailable", "error_code": "role_card_changed"})
                    continue
                primary = max(source_events, key=lambda pair: pair[1].get("occurred_at", ""))[0]
                visibility = change.get("visibility")
                public_verified = False
                sharing_policy = None
                if visibility == "persona":
                    if change.get("dimension") not in {"understanding", "preference", "expression"}:
                        self_results.append({"status": "unavailable", "error_code": "persona_dimension_unavailable"})
                        continue
                    applicability = change.get("applicability")
                    if not isinstance(applicability, dict) or applicability.get("speaker_classes"):
                        self_results.append({"status": "unavailable", "error_code": "persona_scope_detail_unavailable"})
                        continue
                    projected_values = [change.get("statement"), change.get("previous_understanding"),
                                        change.get("counterevidence"), *[
                                            value for values in applicability.values()
                                            if isinstance(values, list) for value in values]]
                    projected_text = "\n".join(value for value in projected_values if isinstance(value, str))
                    quoted_evidence = [item.get("quote") for item in change.get("evidence", [])
                                       if isinstance(item, dict) and isinstance(item.get("quote"), str)]
                    if (_PERSONA_DIRECT_PRIVATE_REFERENCE.search(projected_text)
                            or any(len(quote) >= 8 and quote in projected_text for quote in quoted_evidence)):
                        self_results.append({"status": "unavailable", "error_code": "persona_direct_reference"})
                        continue
                    sharing_policy = PERSONA_SELF_SHARING_POLICY
                    public_verified = True
                state_id = change.get("state_id")
                expected_revision = change.get("expected_revision")
                if state_id is not None:
                    current = next((item for item in context if isinstance(item, dict)
                                    and item.get("state_id") == state_id
                                    and item.get("revision") == expected_revision), None)
                    if current is None or current.get("statement") != change.get("previous_understanding"):
                        raise growth.GrowthStoreError("self_change_revision_unverified")
                    if visibility == "persona" and current.get("visibility") != "persona":
                        self_results.append({"status": "unavailable",
                                             "error_code": "persona_revision_requires_new_state"})
                        continue
                clean_proposal = {key: change[key] for key in (
                    "dimension", "statement", "previous_understanding", "applicability",
                    "counterevidence", "visibility", "stability")}
                try:
                    receipt = growth.persist_acquired_self(
                        conn, scope, source_event_id=primary["event_id"], source_hash=primary["source_hash"],
                        evidence_refs=refs, proposal=clean_proposal, state_id=state_id,
                        expected_revision=expected_revision,
                        persona_visibility_verified=public_verified,
                        role_card_sha256=public_character["sha256"],
                        sharing_policy=sharing_policy)
                    if sharing_policy is not None:
                        receipt = {**receipt, "visibility": "persona", "sharing_policy": sharing_policy}
                    self_results.append(receipt)
                except (growth.GrowthStoreError, OSError, sqlite3.Error, ValueError, TypeError) as exc:
                    self_results.append({"status": "unavailable", "error_code": str(exc)[:80]})
    return {"status": "ok", "receipts": receipts, "questions": question_results,
            "self_changes": self_results}


def _observe(conn, scope, scope_key, payload, *, semantic_assessor=None, root=None):
    event = payload["event"]
    verify_source(conn, scope_key, event)
    if event["event_kind"] != "chat":
        return {"status": "ok", "observed": 0}
    accepted = payload.get("accepted_replies", [])
    relevant = payload.get("relevant", [])
    if not isinstance(accepted, list) or not isinstance(relevant, list) or len(relevant)>3:
        raise growth.GrowthStoreError("usage_evidence_invalid")
    accepted_receipts = set()
    normalized_replies=[]
    accepted_content={}
    for row in accepted:
        if not isinstance(row, dict) or set(row) != {"run_id", "turn_id", "receipt_id", "content"}:
            raise growth.GrowthStoreError("accepted_reply_invalid")
        if any(not isinstance(row[key], str) or not row[key] for key in row):
            raise growth.GrowthStoreError("accepted_reply_invalid")
        if len(row["content"])>2400:
            raise growth.GrowthStoreError("accepted_reply_invalid")
        receipt=(row["run_id"], row["turn_id"], row["receipt_id"])
        accepted_receipts.add(receipt)
        accepted_content[receipt]=row["content"]
        normalized_replies.append(row)
    self_refs=[]
    request_id=payload.get("request_id")
    if (isinstance(request_id,str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}",request_id)
            and any(reply["turn_id"]==request_id for reply in normalized_replies)):
        usage._ensure_schema(conn)
        rows=conn.execute("""SELECT u.candidate_id,u.candidate_revision,u.request_id,r.snapshot_json
            FROM companion_learning_usage_events AS u
            JOIN growth_candidates AS c ON c.scope_key=u.scope_key AND c.candidate_id=u.candidate_id
            JOIN growth_revisions AS r ON r.scope_key=u.scope_key AND r.candidate_id=u.candidate_id
                AND r.revision=u.candidate_revision
            WHERE u.scope_key=? AND u.request_id=? AND u.stage='prompt_assembled'
                AND u.run_id='' AND u.turn_id='' AND u.receipt_id=''
                AND c.kind='acquired_self'
            ORDER BY u.created_at DESC,u.candidate_id LIMIT 3""",(scope_key,request_id)).fetchall()
        for candidate_id,revision,assembled_request_id,stored_snapshot in rows:
            try:
                snapshot=json.loads(stored_snapshot)
                summary=snapshot.get("summary") if isinstance(snapshot,dict) else None
            except (TypeError,json.JSONDecodeError):
                summary=None
            if isinstance(summary,str) and summary.strip():
                self_refs.append({"candidate_id":candidate_id,"revision":revision,
                                  "request_id":assembled_request_id})
    combined=[]
    seen_refs=set()
    for ref in [*relevant,*self_refs]:
        if not isinstance(ref,dict) or set(ref)!={"candidate_id","revision","request_id"}:
            raise growth.GrowthStoreError("usage_refs_invalid")
        identity=(ref.get("candidate_id"),ref.get("revision"),ref.get("request_id"))
        if identity not in seen_refs:
            combined.append(ref);seen_refs.add(identity)
    if len(combined)>6:
        raise growth.GrowthStoreError("usage_evidence_invalid")
    relevant=combined
    if not accepted_receipts:
        return {"status":"ok","observed":0,"usage_events":0}
    observed_request_id = payload.get("request_id")
    typed_request_bound = (isinstance(observed_request_id, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}", observed_request_id)
        and any(reply["turn_id"] == observed_request_id for reply in normalized_replies))
    items=[]
    usage._ensure_schema(conn)
    for ref in relevant:
        if not isinstance(ref,dict) or set(ref)!={"candidate_id","revision","request_id"}:
            raise growth.GrowthStoreError("usage_refs_invalid")
        candidate_id,revision,request_id=ref["candidate_id"],ref["revision"],ref["request_id"]
        if type(revision) is not int or not isinstance(request_id,str):
            raise growth.GrowthStoreError("usage_refs_invalid")
        row=conn.execute("SELECT snapshot_json FROM growth_revisions WHERE scope_key=? AND candidate_id=? AND revision=?",
                         (scope_key,candidate_id,revision)).fetchone()
        if row is None:
            raise growth.GrowthStoreError("candidate_revision_missing")
        prompt_assembled=conn.execute("""SELECT 1 FROM companion_learning_usage_events WHERE scope_key=?
            AND candidate_id=? AND candidate_revision=? AND stage='prompt_assembled' AND request_id=?""",
            (scope_key,candidate_id,revision,request_id)).fetchone()
        if prompt_assembled is None:
            raise growth.GrowthStoreError("usage_context_not_assembled")
        snapshot=json.loads(row[0])
        items.append({"candidate_id":candidate_id,"revision":revision,"request_id":request_id,
                      "summary":snapshot.get("summary","")})
    # A crash after semantic persistence must not spend another model call or
    # reinterpret an already bound receipt. Reconcile its original counting only.
    evidence=[]
    pending=[]
    for item in items:
        cached=None
        rows=conn.execute("""SELECT run_id,turn_id,receipt_id,outcome,basis,evidence_ref,evidence_excerpt
            FROM companion_learning_usage_events WHERE scope_key=? AND candidate_id=? AND candidate_revision=?
            AND request_id=? AND stage='accepted_reply' ORDER BY created_at""",
            (scope_key,item['candidate_id'],item['revision'],item['request_id'])).fetchall()
        for row in rows:
            receipt=(row[0],row[1],row[2])
            if receipt in accepted_content and (row[3]!='applied' or row[6] and row[6] in accepted_content[receipt]):
                cached={**{k:item[k]for k in ['candidate_id','revision','request_id']},
                    'run_id':row[0],'turn_id':row[1],'receipt_id':row[2],'outcome':row[3],
                    'basis':row[4],'evidence_ref':row[5],'excerpt':row[6]}
                break
        if cached:evidence.append(cached)
        else:pending.append(item)
    reused=len(evidence)
    shared = {"pending": [], "cached_count": 0, "bindings": [], "status": "not_requested"}
    if root is not None and typed_request_bound and growth.SELF_GROWTH_RELEASED:
        try:
            from companion_shared_self_usage import load_shared_pending
            shared = load_shared_pending(root, scope, observed_request_id, normalized_replies)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            shared = {**shared, "status": "unavailable"}
    if len(pending) + len(shared["pending"]) > 6:
        raise growth.GrowthStoreError("usage_evidence_invalid")
    pending.extend(shared["pending"])
    memory_count = 0
    memory_reused = 0
    if typed_request_bound:
        from companion_memory_observation import assess_observed_memories
        memory_result = assess_observed_memories(conn, scope, event, normalized_replies,
            observed_request_id, pending, structured_call=semantic_assessor)
        evidence.extend(memory_result["legacy_assessments"])
        memory_count = memory_result["memory_usage_count"]
        memory_reused = memory_result["cached_memory_count"]
    elif pending:
        evidence.extend(usage.assess_semantic_use(pending,event,normalized_replies,structured_call=semantic_assessor))
    shared_keys = {(item["candidate_id"], item["revision"], item["request_id"]) for item in shared["pending"]}
    shared_evidence = [item for item in evidence if (item["candidate_id"], item["revision"], item["request_id"]) in shared_keys]
    evidence = [item for item in evidence if (item["candidate_id"], item["revision"], item["request_id"]) not in shared_keys]
    shared_result = {"recorded": 0, "applied": 0}
    if shared_evidence:
        from companion_shared_self_usage import persist_shared_assessments
        try:
            shared_result = persist_shared_assessments(root, scope, observed_request_id, normalized_replies,
                [{"candidate_id": item["candidate_id"], "revision": item["revision"],
                  "run_id": item["run_id"], "turn_id": item["turn_id"], "receipt_id": item["receipt_id"],
                  "outcome": item["outcome"], "evidence_excerpt": item["excerpt"] if item["outcome"] == "applied" else ""}
                 for item in shared_evidence], shared["bindings"])
        except (OSError, ValueError, TypeError, sqlite3.Error):
            shared["status"] = "unavailable"
    count = shared_result["applied"]
    for item in evidence:
        receipt = (item["run_id"], item["turn_id"], item["receipt_id"])
        if receipt not in accepted_receipts:
            raise growth.GrowthStoreError("usage_assessment_invalid")
        usage.record_outcome(conn, scope, candidate_id=item["candidate_id"],
            revision=item["revision"], request_id=item["request_id"], run_id=item["run_id"],
            turn_id=item["turn_id"], receipt_id=item["receipt_id"], outcome=item["outcome"],
            basis=item["basis"], evidence_ref=item["evidence_ref"],accepted_reply=accepted_content[receipt],
            evidence_excerpt=item["excerpt"])
        current=growth.get_candidate(conn,scope,item["candidate_id"],read_only=True)
        if (item["outcome"] == "applied" and current and current["revision"]==item["revision"]
                and current["state"] in {"trial","retained"} and not current["review_required"]):
            try:
                interaction = growth.record_adoption_result(conn, scope, item["candidate_id"],
                    source_event_id=event["event_id"], source_hash=event["source_hash"], outcome="neutral",
                    result_summary=f"revision {item['revision']} applied; accepted receipt {item['receipt_id']}")
                count += interaction["status"] == "recorded"
            except growth.GrowthStoreError as exc:
                if str(exc) != "independent_source_required":
                    raise
    return {"status": "ok", "observed": count, "usage_events": len(evidence) + memory_count + shared_result["recorded"],
            "semantic_reused":reused + memory_reused + shared["cached_count"],
            "memory_usage_events": memory_count, "shared_self_usage_events": shared_result["recorded"],
            "shared_self_status": shared["status"]}


def dispatch(root, scope, operation, payload):
    scope_key, scope_json = learning._normalize_scope(scope)
    if operation in {"verify", "propose", "outcome"}:
        for original in payload.get("originals", []):
            receipt = learning.dispatch(Path(root), scope, "experience_enqueue", original)
            if receipt.get("status") not in {"queued", "settled"}:
                return {"status": "unavailable", "error_code": receipt.get("code", "source_unavailable")}
    conn = growth.open_growth_store(root)
    try:
        learning._validate_catalog_scope(conn, scope_json)
        if operation == "verify":
            for source in payload["sources"]:
                verify_source(conn, scope_key, source)
            return {"status": "ok"}
        if operation == "propose":
            return _propose(root, conn, scope, scope_key, payload)
        if operation == "outcome":
            return _observe(conn, scope, scope_key, payload, root=root)
        if operation == "self_context":
            situation = payload.get("situation")
            speaker_class = payload.get("speaker_class")
            if not isinstance(situation, str) or not situation.strip() or len(situation) > 500:
                raise growth.GrowthStoreError("acquired_self_read_invalid")
            result = growth.read_acquired_self(root, target_scope=scope,
                authorized_source_scopes=[scope], situation=situation,
                speaker_class=speaker_class, max_chars=900, limit=3)
            return result
        if operation == "context":
            query = payload["query"].strip()[:500]
            if not query:
                return {"status": "ok", "items": []}
            items = growth.project_active_habits(conn, scope, query=query, speaker_id=payload["speaker"],
                                                 scene=scope["kind"], request_id=payload.get("requestId"), limit=3)
            request_id=payload.get("requestId")
            if isinstance(request_id,str):
                for item in items:
                    usage.record_context(conn,scope,candidate_id=item["candidate_id"],revision=item["revision"],
                                         request_id=request_id,stage="retrieved")
            withdrawn = any(
                payload["speaker"] in row["applicability"].get("speaker_ids", [])
                and scope["kind"] in row["applicability"].get("scenes", [])
                and any(term.casefold() in query.casefold() for term in row["applicability"].get("trigger_terms", []))
                for row in growth.list_candidates(conn, scope, state="withdrawn", limit=40, read_only=True)
            )
            return {"status": "ok", "items": [{k: item[k] for k in ("candidate_id", "revision", "summary", "kind")} for item in items],
                    "withdrawn": withdrawn}
        if operation == "question_context":
            import companion_own_questions as own_questions
            listed = own_questions.list_questions(root, scope, limit=100)
            items = [{"question_id": item["question_id"], "revision": item["revision"],
                      "question": item["question"][:220]}
                     for item in listed.get("items", [])
                     if item.get("state") in {"open", "partial"}
                     and isinstance(item.get("question_id"), str)
                     and type(item.get("revision")) is int
                     and isinstance(item.get("question"), str)][:3]
            return {"status": "ok", "items": items}
        if operation == "usage_context":
            refs=payload.get("refs")
            if not isinstance(refs,list) or not refs or len(refs)>6:
                raise growth.GrowthStoreError("usage_refs_invalid")
            results=[]
            for ref in refs:
                if not isinstance(ref,dict) or set(ref)!={"candidate_id","revision"}:
                    raise growth.GrowthStoreError("usage_refs_invalid")
                results.append(usage.record_context(conn,scope,candidate_id=ref["candidate_id"],
                    revision=ref["revision"],request_id=payload.get("requestId"),stage="prompt_assembled"))
            return {"status":"ok","items":results}
        if operation == "maintain":
            now = datetime.now(timezone.utc)
            return {"status": "ok", "decay": growth.decay_candidates(conn, scope, now=now),
                    "weekly": growth.weekly_curate(conn, scope, now=now, week_key=payload["week"])}
        raise growth.GrowthStoreError("operation_invalid")
    finally:
        conn.close()


if __name__ == "__main__":
    try:
        request = json.loads(sys.stdin.buffer.read(100_000))
        result = dispatch(**request)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, learning._Refused) as exc:
        code = str(exc) if isinstance(exc, growth.GrowthStoreError) else "growth_unavailable"
        result = {"status": "unavailable", "error_code": code}
    print(json.dumps(result, ensure_ascii=True))
