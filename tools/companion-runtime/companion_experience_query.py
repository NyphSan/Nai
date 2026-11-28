"""Read-only, scope-bound lookup for settled companion experience candidates.

This module intentionally provides bounded lexical matching only. It does not
infer scopes, perform semantic search, mutate the database, or change callers.
"""

from __future__ import annotations

import json
import hashlib
import importlib.util
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


MAX_SCOPE_KEYS = 64
MAX_QUERY_CHARS = 240
MAX_LIMIT = 8
MAX_LEXICAL_POOL = 4
MAX_RECENT_COMPLEMENT = 4
MAX_RERANK_SELECTIONS = 4
_WORD_RE = re.compile(r"[a-z0-9]+", re.IGNORECASE)
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_CJK_GENERIC = {
    "任务", "分析", "出来", "结果", "看看", "一下", "可以", "这个", "那个",
    "怎么", "如何", "继续", "刚才", "现在", "事情", "问题", "告诉", "帮我",
    "务分", "析出", "来吗", "了吗", "来了", "什么", "怎么样", "是否", "进度",
    "准备", "完成", "好了", "报告", "喜欢", "偏好", "你喜", "哪种", "种音",
}
_LATIN_GENERIC = {"task", "tasks", "analysis", "question", "answer", "result", "status", "done", "ready", "available", "update", "issue", "work", "today", "yesterday", "come", "out"}
_YOU_PREFERENCE_QUESTION = re.compile(
    r"你(?:们)?(?:自己)?(?:更)?(?:喜欢|偏好|喜好).{0,8}(?:什么|哪些|哪种|啥)"
)
_OWN_MEMORY_QUESTION = re.compile(
    r"我(?:的|说过?|想|喜欢|希望|以前|之前|现在|住|不吃|叫)|(?:称呼|叫)我|(?:替|给|帮)我.{0,12}(?:选|点|约|订)"
    r"|(?:当前|这位)(?:发言者|说话者|成员|用户)|对方"
)
_EXPLICIT_RECALL = re.compile(r"还记得|记不记得|回忆一下|以前(?:提|说|聊)|上次(?:提|说|聊)|do you remember|recall", re.I)
_EXPLICIT_AGREEMENT = re.compile(r"^\s*(?:(?:我和你|我们)(?:先)?约定(?!过|是否|吗)|(?:明确)?约定(?:好了)?[：:])")
_SELF_IDENTITY = re.compile(r"^\s*(?:我的名字(?:是|叫)|我本人(?:叫|名叫)|以后(?:就)?叫我)\s*[^：:。！？，、\s]")
_UNCONFIRMED_DECLARATION = re.compile(r"[？?]|(?:吗|么|可不可以)[。！!]?$")
_AGE_SCALE_DAYS = {"chat": 30, "desktop": 30, "exploration": 90, "tool_result": 90}


def _default_recall_rank(score, exact_match, event, query, now):
    """Reduce borderline default matches without making an old source unavailable."""
    scale = _AGE_SCALE_DAYS.get(event.get("event_kind"))
    retention = event.get("retention_kind")
    if retention is None and event.get("organizer_version"):
        retention = source_retention_kind(event)
    if (scale is None or isinstance(event.get("correction"), dict)
            or retention in {"explicit_agreement", "self_identity"}
            or exact_match or _EXPLICIT_RECALL.search(query)):
        return score
    try:
        occurred = datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
        days = max(0, (now - occurred).total_seconds() / 86400)
    except (TypeError, ValueError, KeyError, AttributeError):
        return score
    return score - min(2, days / scale)


def _query_terms(query: str) -> tuple[set[str], set[str]]:
    """Return specific Latin words and Chinese character bigrams."""
    lowered = query.casefold()
    words = set(_WORD_RE.findall(lowered)) - _LATIN_GENERIC
    han_runs = _CJK_RUN_RE.findall(lowered)
    bigrams: set[str] = set()
    for run in han_runs:
        bigrams.update(run[index:index + 2] for index in range(len(run) - 1)
                       if run[index:index + 2] not in _CJK_GENERIC)
    return words, bigrams


def _match_reason(summary: str, query: str, words: set[str], bigrams: set[str]) -> tuple[int, str, bool] | None:
    folded = summary.casefold()
    word_hits = sorted(term for term in words if term in folded)
    candidate_bigrams = {run[index:index + 2] for run in _CJK_RUN_RE.findall(folded)
                         for index in range(len(run) - 1)
                         if run[index:index + 2] not in _CJK_GENERIC}
    han_hits = sorted(term for term in bigrams if term in candidate_bigrams)
    exact_phrase = query.strip().casefold().rstrip("？?。！!") in folded
    # A lone shared bigram is too weak. Short concrete queries such as
    # "生日" and "香菜" remain useful through exact phrase containment.
    if not word_hits and len(han_hits) < 2 and not exact_phrase:
        return None
    # Ranking is lexical relevance only, not semantic confidence.
    score = len(word_hits) * 4 + len(han_hits)
    if exact_phrase:
        score += 8
    parts = []
    if word_hits:
        parts.append("词项命中：" + "、".join(word_hits[:6]))
    if han_hits:
        parts.append("中文片段命中：" + "、".join(han_hits[:8]))
    if exact_phrase:
        parts.append("包含查询词项")
    return score, "；".join(parts), exact_phrase


def _pool_candidate_id(scope_key: str, event_id: str, source_hash: str) -> str:
    """Stable opaque identifier bound to the exact scoped source event."""
    return hashlib.sha256(f"{scope_key}\0{event_id}\0{source_hash}".encode("utf-8")).hexdigest()[:32]


def _trusted_subject(actor_id: str) -> str:
    # Only an explicit actor label proves this was authored by Nai. Unknown
    # actor labels stay on the participant side instead of being guessed.
    return "nai" if actor_id.casefold() == "nai" else "participant"


def experience_attribution(event: dict) -> dict[str, Any]:
    actor_id = event.get("actor_id")
    facts = event.get("facts")
    if not isinstance(actor_id,str) or not isinstance(facts,str):
        return {"speaker_id":None,"about_actor_id":None,"statement_kind":"unknown"}
    quote = re.match(r"^([^，。！？\s]{1,16}?)(?:说|告诉我)\s*[：:]",facts.strip())
    if quote:
        response = re.search(r"(?:[。！？])((?:我自己|我本人)[^。！？]{1,80})",facts)
        return {"speaker_id":actor_id,"about_actor_id":None,"about_label":quote[1],"statement_kind":"reported",
                **({"speaker_response_quote":response[1]} if response else {})}
    if re.search(r"(?:假如|假设|如果)",facts):
        return {"speaker_id":actor_id,"about_actor_id":None,"statement_kind":"hypothetical"}
    correction = event.get("correction")
    if (isinstance(correction,dict) and correction.get("actor_id")==actor_id
            and isinstance(correction.get("evidence_quote"),str) and correction["evidence_quote"] in facts):
        return {"speaker_id":actor_id,"about_actor_id":actor_id,"statement_kind":"direct"}
    if actor_id=="nai" and event.get("event_kind") in {"exploration","tool_result"}:
        return {"speaker_id":actor_id,"about_actor_id":"nai","statement_kind":"direct"}
    if re.match(r"^(?:我|下(?:周|星期).{0,5}是我的|(?:还是|改成|以后)?叫我|我们)",facts.strip()):
        return {"speaker_id":actor_id,"about_actor_id":actor_id,"statement_kind":"direct"}
    return {"speaker_id":actor_id,"about_actor_id":None,"statement_kind":"unknown"}


def source_retention_kind(event: dict, proposal=None) -> str | None:
    """Classify only an explicit declaration in the accepted source, not in a model summary."""
    if event.get("event_kind") not in {"chat", "desktop"} or event.get("actor_id") in {None, "nai"}:
        return None
    facts = event.get("facts")
    if (not isinstance(facts, str) or _UNCONFIRMED_DECLARATION.search(facts.strip())
            or experience_attribution(event)["statement_kind"] in {"reported", "hypothetical"}):
        return None
    if _EXPLICIT_AGREEMENT.match(facts):
        return "explicit_agreement"
    if _SELF_IDENTITY.match(facts):
        return "self_identity"
    if isinstance(proposal, dict) and experience_attribution(event)["statement_kind"] == "direct":
        kind, quote = proposal.get("kind"), proposal.get("evidence_quote")
        if (kind in {"explicit_agreement", "self_identity"} and isinstance(quote, str)
                and 4 <= len(quote.strip()) <= 160 and quote.strip() in facts):
            return kind
    return None


def _cue_match(event: dict, query: str, words: set[str], bigrams: set[str]) -> tuple[int, str, bool] | None:
    cues = event.get("retrieval_cues")
    if not isinstance(cues,list):
        return None
    matches = [_match_reason(cue,query,words,bigrams) for cue in cues[:6] if isinstance(cue,str) and 1<=len(cue)<=48]
    best = max((match for match in matches if match), default=None)
    return (best[0], "命中整理时保存的提问线索", best[2]) if best else None


def _supports_query_claim(event: dict, query: str) -> bool:
    # Retrieval cues can suggest associations. An explicit diagnosis, allergy,
    # or authorization must have that predicate in the underlying evidence.
    predicates = ("过敏","确诊","授权","批准")
    source = event.get("facts","")
    return isinstance(source,str) and all(word not in query or word in source for word in predicates)


def _projection_sql(connection):
    exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='experience_retrieval_projection'").fetchone()
    if not exists:
        return "", "'[]'", "'missing'"
    spec = importlib.util.spec_from_file_location("_recall_projection",Path(__file__).with_name("companion_experience_projection.py"))
    if spec is None or spec.loader is None:
        return "", "'[]'", "'missing'"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    version = module.INDEX_VERSION.replace("'","''")
    join = f""" LEFT JOIN experience_retrieval_projection p
        ON p.scope_key=c.scope_key AND p.candidate_id=c.candidate_id
        AND p.source_hash=c.source_hash AND p.source_hash=e.source_hash
        AND p.candidate_revision=c.revision AND p.index_version='{version}'"""
    return join, "coalesce(p.retrieval_cues_json,'[]')", "coalesce(p.cue_status,'missing')"


def experience_projection_health(connection, scope_keys):
    if not scope_keys or not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='experience_candidates'").fetchone():
        return {"status":"empty","current":0,"indexed":0}
    join, _, status = _projection_sql(connection)
    placeholders = ",".join("?" for _ in scope_keys)
    total, indexed = connection.execute(f"""SELECT count(*),coalesce(sum(CASE WHEN {status}='ready' THEN 1 ELSE 0 END),0)
        FROM experience_candidates c JOIN experience_events e ON e.scope_key=c.scope_key AND e.event_id=c.event_id
        {join} WHERE c.scope_key IN ({placeholders}) AND e.state='settled' AND e.candidate_id=c.candidate_id""",scope_keys).fetchone()
    return {"status":"empty" if not total else "ready" if indexed==total else "partial",
            "current":total,"indexed":indexed}


def _anchor_sql(anchors: list[str], cues_sql: str) -> str:
    return " OR ".join("instr(lower(c.summary),?)>0 OR EXISTS (SELECT 1 FROM "
                       f"json_each(CASE WHEN json_valid({cues_sql}) THEN {cues_sql} ELSE '[]' END) AS cue "
                       "WHERE cue.type='text' AND instr(lower(cue.value),?)>0)"
                       for _ in anchors)


def _indexed_event(event: dict, projected: str) -> dict:
    try:
        cues = json.loads(projected)
    except (TypeError,json.JSONDecodeError):
        cues = []
    return {**event,"retrieval_cues":cues if cues==event.get("retrieval_cues") else []}


def load_experience_recall_pool(
    connection: sqlite3.Connection,
    scope_keys: Iterable[str],
    query: str,
    semantic_terms: Iterable[str] = (),
    requester_ids: dict[str,str] | None = None,
    actor_id: str | None = None,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Load a bounded candidate pool for an internal semantic reranker.

    Lexical matches rank first. A small recent complement is included to let a
    downstream semantic classifier assess paraphrases; complement rows are
    candidates for review only and must never be injected automatically.
    """
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("connection must be sqlite3.Connection")
    if not isinstance(query, str) or len(query) > MAX_QUERY_CHARS:
        raise ValueError(f"query must be a string of at most {MAX_QUERY_CHARS} characters")
    keys = list(scope_keys)
    if len(keys) > MAX_SCOPE_KEYS:
        raise ValueError(f"scope_keys may contain at most {MAX_SCOPE_KEYS} keys")
    if any(not isinstance(key, str) or not key or len(key) > 200 for key in keys):
        raise ValueError("scope_keys must contain non-empty strings of at most 200 characters")
    keys = list(dict.fromkeys(keys))
    if not keys or not query.strip():
        return []
    asking_nai = bool(_YOU_PREFERENCE_QUESTION.search(re.sub(r"[\s，。！？、,:;?!]+", "", query)))
    asking_self = not asking_nai and bool(_OWN_MEMORY_QUESTION.search(query))
    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?)",
        ("experience_events", "experience_candidates"),
    )}
    if tables != {"experience_events", "experience_candidates"}:
        return []

    placeholders = ",".join("?" for _ in keys)
    words, bigrams = _query_terms(query)
    extra = list(semantic_terms)
    if len(extra) > 8 or any(not isinstance(term,str) or not 2 <= len(term) <= 30 for term in extra):
        raise ValueError("experience_query_terms_invalid")
    anchors = sorted(words | bigrams | {term.casefold() for term in extra if term.strip()}, key=lambda term:(-len(term),term))[:32]
    projection_join, cues_sql, index_status = _projection_sql(connection)
    base = f"""SELECT c.scope_key, c.candidate_id, c.event_id, c.source_hash,
                   c.summary, e.event_json, c.revision, {cues_sql}, {index_status}
            FROM experience_candidates AS c
            JOIN experience_events AS e
              ON e.scope_key = c.scope_key AND e.event_id = c.event_id
            {projection_join}
            WHERE c.scope_key IN ({placeholders})
              AND e.state = 'settled'
              AND e.candidate_id = c.candidate_id"""
    parameters = keys
    if actor_id is not None:
        if not isinstance(actor_id,str) or not 1<=len(actor_id)<=160:
            raise ValueError("actor_id_invalid")
        base += " AND json_extract(CASE WHEN json_valid(e.event_json) THEN e.event_json ELSE '{}' END,'$.actor_id')=?"
        parameters = [*keys,actor_id]
    latest = " ORDER BY c.created_at DESC, c.event_id DESC"
    anchor_rows = []
    if anchors:
        clauses = _anchor_sql(anchors,cues_sql)
        anchor_rows = connection.execute(f"{base} AND ({clauses}){latest} LIMIT 128",
                                         [*parameters,*(term for term in anchors for _ in range(2))]).fetchall()
    recent_rows = connection.execute(f"{base}{latest} LIMIT 16", parameters).fetchall()
    rows = list({(row[0],row[2]):row for row in [*anchor_rows,*recent_rows]}.values())
    ranked: list[tuple[float, str, str, dict[str, Any]]] = []
    now = now or datetime.now(timezone.utc)
    related: list[tuple[float, str, str, dict[str, Any]]] = []
    recent: list[tuple[str, str, dict[str, Any]]] = []
    for scope_key, stored_candidate_id, event_id, source_hash, summary, event_json, revision, indexed_cues, cue_status in rows:
        if not isinstance(summary, str) or not summary.strip():
            continue
        try:
            event = json.loads(event_json)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(event, dict):
            continue
        if not _supports_query_claim(event,query):
            continue
        actor_id = event.get("actor_id")
        occurred_at = event.get("occurred_at")
        kind = event.get("event_kind")
        if not all(isinstance(value, str) and value for value in (actor_id, occurred_at, kind)):
            continue
        if asking_nai and _trusted_subject(actor_id) != "nai":
            continue
        attribution = experience_attribution(event)
        if asking_self and requester_ids is not None and (
            requester_ids.get(scope_key)!=actor_id or attribution.get("about_actor_id")!=actor_id
        ):
            continue
        candidate_id = _pool_candidate_id(scope_key, event_id, source_hash)
        # Stored IDs are produced from these exact source fields by the writer.
        if candidate_id != stored_candidate_id:
            continue
        match = (_match_reason(summary, query, words, bigrams) or _cue_match(_indexed_event(event,indexed_cues),query,words,bigrams)) if words or bigrams else None
        record = {
            "candidate_id": candidate_id,
            "summary": summary,
            "actor_id": actor_id,
            "subject": _trusted_subject(actor_id),
            "event_id": event_id,
            "occurred_at": occurred_at,
            "kind": kind,
            "source_refs": [{"scope_key": scope_key, "event_id": event_id, "source_hash": source_hash}],
            "confidence": "candidate",
            "revision": revision,
            "attribution": attribution,
            "cue_status": cue_status,
        }
        correction = event.get("correction")
        if isinstance(correction,dict) and isinstance(correction.get("supersedes_candidate_id"),str):
            record["supersedes_candidate_id"] = correction["supersedes_candidate_id"]
        if match is not None:
            score, reason, exact_match = match
            record.update({"retrieval": "lexical", "lexical_rank": score, "lexical_reason": reason})
            ranked.append((_default_recall_rank(score, exact_match, event, query, now), occurred_at, event_id, record))
        elif (hits := [term for term in anchors if term in summary.casefold()]):
            record.update({"retrieval": "scope_wide_complement", "lexical_rank": None, "lexical_reason": None})
            rank = _default_recall_rank(sum(len(term) for term in hits), False, event, query, now)
            related.append((rank, occurred_at, event_id, record))
        else:
            record.update({"retrieval": "recent_complement", "lexical_rank": None, "lexical_reason": None})
            recent.append((occurred_at, event_id, record))

    ranked.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    related.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    recent.sort(key=lambda item: (item[0], item[1]), reverse=True)
    selected = [item[3] for item in ranked[:MAX_LEXICAL_POOL]]
    selected.extend(item[3] for item in related[:min(MAX_RECENT_COMPLEMENT,MAX_LIMIT-len(selected))])
    remaining = MAX_LIMIT - len(selected)
    selected.extend(item[2] for item in recent[:min(MAX_RECENT_COMPLEMENT, remaining)])
    return selected


def select_reranked_experiences(
    pool: list[dict[str, Any]],
    model_output: dict[str, Any],
) -> list[dict[str, Any]]:
    """Validate explicit semantic selections against the trusted recall pool.

    The model may return only ``candidate_id``, ``subject``, and ``reason``.
    Sources and actor IDs always come from the pool; invented or modified
    provenance fields are rejected.
    """
    def invalid(code: str) -> None:
        raise ValueError(f"experience_rerank_invalid:{code}")

    if not isinstance(pool, list) or len(pool) > MAX_LIMIT or not isinstance(model_output, dict):
        invalid("pool_or_output_shape")
    if set(model_output) != {"selections"} or not isinstance(model_output["selections"], list):
        invalid("selection_list_required")
    if len(model_output["selections"]) > MAX_RERANK_SELECTIONS:
        invalid("selection_limit")

    trusted: dict[str, dict[str, Any]] = {}
    for record in pool:
        if not isinstance(record, dict):
            invalid("pool_record_invalid")
        required = {"candidate_id", "actor_id", "subject", "event_id", "source_refs"}
        if not required.issubset(record):
            invalid("pool_record_invalid")
        candidate_id, actor_id = record["candidate_id"], record["actor_id"]
        if not isinstance(candidate_id, str) or not isinstance(actor_id, str) or not actor_id:
            invalid("pool_identity_invalid")
        if record["subject"] != _trusted_subject(actor_id):
            invalid("pool_subject_invalid")
        refs = record["source_refs"]
        if not isinstance(refs, list) or len(refs) != 1 or not isinstance(refs[0], dict):
            invalid("pool_source_invalid")
        ref = refs[0]
        if set(ref) != {"scope_key", "event_id", "source_hash"}:
            invalid("pool_source_invalid")
        if not all(isinstance(ref[key], str) and ref[key] for key in ("scope_key", "event_id", "source_hash")):
            invalid("pool_source_invalid")
        if ref["event_id"] != record["event_id"] or candidate_id != _pool_candidate_id(
            ref["scope_key"], ref["event_id"], ref["source_hash"]
        ):
            invalid("pool_source_mismatch")
        if candidate_id in trusted:
            invalid("pool_duplicate_id")
        trusted[candidate_id] = record

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for selection in model_output["selections"]:
        if not isinstance(selection, dict) or set(selection) != {"candidate_id", "subject", "reason"}:
            invalid("selection_shape")
        candidate_id, subject, reason = (
            selection["candidate_id"], selection["subject"], selection["reason"]
        )
        if not isinstance(candidate_id, str) or candidate_id not in trusted:
            invalid("candidate_outside_pool")
        if candidate_id in seen:
            invalid("duplicate_selection")
        if not isinstance(subject, str) or subject not in {"participant", "nai"}:
            invalid("subject_invalid")
        if subject != trusted[candidate_id]["subject"]:
            invalid("subject_mismatch")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 240:
            invalid("reason_invalid")
        seen.add(candidate_id)
        result.append({**trusted[candidate_id], "reason": reason.strip()})
    return result


def search_experience_candidates(
    connection: sqlite3.Connection,
    scope_keys: Iterable[str],
    query: str,
    limit: int = 4,
    requester_ids: dict[str,str] | None = None,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Find relevant candidates only inside caller-authorized exact scopes.

    ``connection`` must point at a database containing ``experience_events``
    and ``experience_candidates``. ``scope_keys`` are treated as exact opaque
    identifiers; no related or inferred scopes are added. Results are ordered
    by relevance, bounded default age adjustment and newest event time.
    """
    if not isinstance(connection, sqlite3.Connection):
        raise TypeError("connection must be sqlite3.Connection")
    if not isinstance(query, str) or len(query) > MAX_QUERY_CHARS:
        raise ValueError(f"query must be a string of at most {MAX_QUERY_CHARS} characters")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")
    limit = min(limit, MAX_LIMIT)

    keys = list(scope_keys)
    if len(keys) > MAX_SCOPE_KEYS:
        raise ValueError(f"scope_keys may contain at most {MAX_SCOPE_KEYS} keys")
    if any(not isinstance(key, str) or not key or len(key) > 200 for key in keys):
        raise ValueError("scope_keys must contain non-empty strings of at most 200 characters")
    # Preserve exact scope membership while removing duplicates and bounding
    # the SQL parameter list.
    keys = list(dict.fromkeys(keys))
    if not keys or not query.strip():
        return []

    tables = {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?)",
        ("experience_events", "experience_candidates"),
    )}
    if tables != {"experience_events", "experience_candidates"}:
        return []

    words, bigrams = _query_terms(query)
    asking_nai = bool(_YOU_PREFERENCE_QUESTION.search(re.sub(r"[\s，。！？、,:;?!]+", "", query)))
    asking_self = not asking_nai and bool(_OWN_MEMORY_QUESTION.search(query))
    if not words and not bigrams:
        return []

    placeholders = ",".join("?" for _ in keys)
    anchors = sorted(words | bigrams, key=lambda term: (-len(term), term))[:32]
    projection_join, cues_sql, index_status = _projection_sql(connection)
    clauses = _anchor_sql(anchors,cues_sql)
    rows = connection.execute(
        f"""SELECT c.summary, c.scope_key, c.event_id, c.source_hash,
                   e.event_json, e.state, e.candidate_id, c.revision, {cues_sql}, {index_status}
            FROM experience_candidates AS c
            JOIN experience_events AS e
              ON e.scope_key = c.scope_key AND e.event_id = c.event_id
            {projection_join}
            WHERE c.scope_key IN ({placeholders})
              AND e.state = 'settled'
              AND e.candidate_id = c.candidate_id
              AND ({clauses})
            ORDER BY c.created_at DESC, c.event_id DESC
            LIMIT 512""",
        [*keys,*(term for term in anchors for _ in range(2))],
    ).fetchall()

    matches: list[tuple[float, str, dict[str, Any]]] = []
    now = now or datetime.now(timezone.utc)
    for summary, scope_key, event_id, source_hash, event_json, _state, _candidate_id, revision, indexed_cues, cue_status in rows:
        if not isinstance(summary, str) or not summary.strip():
            continue
        try:
            event = json.loads(event_json)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(event, dict):
            continue
        if not _supports_query_claim(event,query):
            continue
        actor_id = event.get("actor_id")
        occurred_at = event.get("occurred_at")
        kind = event.get("event_kind")
        if not all(isinstance(value, str) and value for value in (actor_id, occurred_at, kind)):
            continue
        if asking_nai and _trusted_subject(actor_id) != "nai":
            continue
        attribution = experience_attribution(event)
        if asking_self and requester_ids is not None and (
            requester_ids.get(scope_key)!=actor_id or attribution.get("about_actor_id")!=actor_id
        ):
            continue
        match = _match_reason(summary, query, words, bigrams) or _cue_match(_indexed_event(event,indexed_cues),query,words,bigrams)
        if match is None:
            continue
        score, reason, exact_match = match
        result = {
            "candidate_id": _candidate_id,
            "summary": summary,
            "actor_id": actor_id,
            "event_id": event_id,
            "occurred_at": occurred_at,
            "kind": kind,
            "provenance": {"scope_key": scope_key, "source_hash": source_hash},
            "confidence": "candidate",
            "revision": revision,
            "attribution": attribution,
            "cue_status": cue_status,
            "reason": reason,
        }
        correction = event.get("correction")
        if isinstance(correction,dict) and isinstance(correction.get("supersedes_candidate_id"),str):
            result["supersedes_candidate_id"] = correction["supersedes_candidate_id"]
        matches.append((_default_recall_rank(score, exact_match, event, query, now), occurred_at, result))

    matches.sort(key=lambda item: (item[0], item[1], item[2]["event_id"]), reverse=True)
    return [result for _, _, result in matches[:limit]]
