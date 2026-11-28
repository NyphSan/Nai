"""Owner diagnostics projected from the existing FIFO and capability ledgers."""
from base64 import urlsafe_b64decode, urlsafe_b64encode
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from time import monotonic
from urllib.parse import parse_qs

from admin_config import ConfigError, available_scopes, read

SCOPE_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
ACTION_ID = re.compile(r"act_[0-9a-f]{64}")
SEND_ID = re.compile(r"-?[0-9]{1,24}")
EVENT_ID = re.compile(r"(?:qq|result|mood-daily|mood-wake|growth|growth-reflection|appearance|appearance-result|heartbeat):[a-zA-Z0-9:_.-]{1,160}")
EVENT_KINDS = {
    "qq_message", "mood_daily", "mood_wake", "growth_reflection", "task_result", "heartbeat",
    "appearance_recognition", "appearance_result", "autonomous_delivery",
}
EXEC_STATES = {"completed", "complete", "failed", "interrupted", "silent", "refused", "cancelled", "submitted",
               "recognized", "source_unavailable", "queued", "running", "delivering", "ready", "delivered", "unknown"}
SEND_STATES = {"not_started", "pending", "accepted", "rejected", "unknown", "unconfirmed", "silent"}
OUTCOMES = {"all", "completed", "silent", "failed", "interrupted", "unknown", "pending", "accepted", "rejected"}
DIAGNOSTIC = ("failed", "interrupted", "unknown", "rejected")
NO_DISPLAY = "unobserved"
REASONS = {
    "owner_recovery_pending", "attempt_interrupted", "artifact_integrity_failed", "artifact_missing",
    "image_item_missing", "image_generation_failed", "image_generation_timeout", "generation_interrupted",
    "task_timeout", "claim_outcome_unknown", "source_unavailable", "scope_mismatch", "route_inactive",
    "role_timeout", "native_transport_error", "provider_unavailable", "send_rejected", "send_unknown",
    "send_attempt_interrupted", "bridge_unavailable", "bilibili_authorization_missing", "policy_refused",
    "input_invalid", "result_unavailable", "worker_exited", "capability_disabled", "action_unavailable",
}


def _recognized(value, pattern):
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _reason(value):
    if value is None or value == "":
        return None
    return value if isinstance(value, str) and value in REASONS else "diagnostic_redacted"


def _time(value):
    if not isinstance(value, str) or len(value) > 35 or "T" not in value:
        raise ValueError("time_invalid")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("time_zone_required")
    return parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _decode_cursor(raw, fingerprint):
    if not raw:
        return None
    if len(raw) > 320 or not re.fullmatch(r"[A-Za-z0-9_-]+", raw):
        raise ValueError("cursor_invalid")
    stamp, source, key, matched = json.loads(urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    valid_key = (isinstance(key, str) and (re.fullmatch(r"[0-9]{1,20}", key) or UUID.fullmatch(key)))
    if (not isinstance(source, str) or not re.fullmatch(r"[et]:[A-Za-z0-9_-]{1,80}", source)
            or not valid_key or matched != fingerprint):
        raise ValueError("cursor_invalid")
    return _time(stamp), source, key


def _encode_cursor(order, fingerprint):
    return urlsafe_b64encode(json.dumps([*order, fingerprint], separators=(",", ":")).encode()).decode().rstrip("=")


def _filters(raw, now):
    accepted = {"view", "scope", "since", "until", "task_id", "outcome", "cursor", "limit"}
    if len(raw) > 1024:
        raise ValueError("query_too_large")
    args = parse_qs(raw, strict_parsing=True, keep_blank_values=True, max_num_fields=len(accepted)) if raw else {}
    if set(args) - accepted or any(len(value) != 1 or not value[0] for value in args.values()):
        raise ValueError("query_invalid")
    q = {key: value[0] for key, value in args.items()}
    view, scope = q.get("view", "activity"), q.get("scope", "all")
    outcome, task = q.get("outcome", "all"), q.get("task_id")
    limit = q.get("limit", "25")
    if (view not in {"activity", "diagnostic"} or not SCOPE_ID.fullmatch(scope) or outcome not in OUTCOMES
            or task is not None and not UUID.fullmatch(task) or not re.fullmatch(r"[0-9]{1,2}", limit)
            or not 1 <= int(limit) <= 50):
        raise ValueError("filter_invalid")
    date_filter = q.get("since", "recent")
    since = None if date_filter == "all" else (_time((now - timedelta(days=7)).isoformat()) if date_filter == "recent" else _time(date_filter))
    until = _time(q["until"]) if "until" in q else None
    if since and until and since > until:
        raise ValueError("time_range_invalid")
    fingerprint = hashlib.sha256(json.dumps([view, scope, outcome, task, date_filter, until]).encode()).hexdigest()[:12]
    return view, scope, outcome, task, since, until, int(limit), fingerprint, _decode_cursor(q.get("cursor"), fingerprint)


@contextmanager
def _reader(path):
    path = Path(path).absolute()
    try:
        resolved = path.resolve(strict=True)
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError("unsafe_store") from None
        yield None
        return
    if resolved != path or path.is_symlink() or not path.is_file():
        raise ValueError("unsafe_store")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        budget = iter(range(250))
        db.set_progress_handler(lambda: next(budget, None) is None, 1000)
        yield db


def _binding(scope):
    root = scope["root"]
    session, bot = scope["session"], scope["bot"]
    if scope["kind"] == "private":
        peer = scope["peer"]
        state = root / "qq-worker-state"
        return f"private:{session}:{peer}:{bot}", state / "deferred-tasks.sqlite", state / "accepted-ledger.sqlite", peer, ("ledger_meta", "thread_id", session)
    worker = read(root / "worker-group.json")
    peer = worker.get("group_id")
    if not isinstance(peer, str) or not re.fullmatch(r"[1-9][0-9]{0,15}", peer) or scope["label"] != f"群 {peer}":
        raise ValueError("scope_binding_invalid")
    identity = hashlib.sha256(json.dumps({"sessionId": session, "groupId": peer, "botId": bot, "accountId": bot},
                                        separators=(",", ":")).encode()).hexdigest()
    state = root / "qq-group-worker-state"
    return f"group:{session}:{peer}:{bot}", state / f"deferred-{identity}.sqlite", state / f"terminal-{identity}.sqlite", peer, ("terminal_meta", "identity", identity)


def _columns(db, table):
    return {r[1] for r in db.execute(f"PRAGMA table_info({table})")}


def _case_outcome():
    return """CASE WHEN send_state IN ('unknown','unconfirmed') OR execution_state='unknown' THEN 'unknown'
                WHEN state='interrupted' OR execution_state='interrupted' THEN 'interrupted'
                WHEN execution_state IN ('failed','source_unavailable') THEN 'failed'
                WHEN send_state='rejected' OR execution_state IN ('refused','cancelled') THEN 'rejected'
                WHEN send_state='silent' OR execution_state='silent' THEN 'silent'
                WHEN send_state='accepted' THEN 'accepted'
                WHEN state IN ('queued','started') OR execution_state IN ('queued','submitted','running','delivering') THEN 'pending'
                WHEN execution_state IN ('completed','complete','recognized','ready','delivered') THEN 'completed'
                ELSE 'unobserved' END"""


def _select_page(db, projection, where, values, source, filters):
    view, _scope, outcome, _task, since, until, limit, _fingerprint, cursor = filters
    clauses = ["occurred_at IS NOT NULL"]
    params = list(values)
    if since:
        clauses.append("occurred_at>=?"); params.append(since)
    if until:
        clauses.append("occurred_at<=?"); params.append(until)
    if outcome != "all":
        clauses.append("outcome=?"); params.append(outcome)
    if view == "diagnostic":
        clauses.append("outcome IN (?,?,?,?)"); params.extend(DIAGNOSTIC)
    if cursor:
        stamp, last_source, last_key = cursor
        if source == last_source:
            clauses.append("(occurred_at<? OR (occurred_at=? AND record_key<?))")
            params.extend((stamp, stamp, last_key))
        else:
            clauses.append("occurred_at" + ("<=" if source < last_source else "<") + "?"); params.append(stamp)
    params.append(limit + 1)
    return db.execute(f"""WITH records AS ({projection} WHERE {where}),
        classified AS (SELECT *, {_case_outcome()} AS outcome FROM records)
        SELECT * FROM classified WHERE {' AND '.join(clauses)}
        ORDER BY occurred_at DESC,record_key DESC LIMIT ?""", params).fetchall()


def _tasks(db, scope, peer, source, filters):
    if not db:
        return False, []
    cols = _columns(db,"deferred_tasks")
    if not {"task_id","result_id","run_id","status","receipt_id","receipt_state","unknown_reason","created_at",
            "session_id","bot_id","group_id"}.issubset(cols):
        return False, []
    optional = lambda column: column if column in cols else "NULL"
    where = "session_id=? AND bot_id=? AND length(task_id)=36"
    values = [scope["session"], scope["bot"]]
    if scope["kind"] == "group":
        where += " AND group_id=?"; values.append(peer)
        if "conversation_kind" in cols:
            where += " AND conversation_kind='group'"
    elif {"conversation_kind","conversation_id"}.issubset(cols):
        where += " AND conversation_kind='private' AND conversation_id=?"; values.append(peer)
    else:
        return False, []
    if filters[3]:
        where += " AND task_id=?"; values.append(filters[3])
    reason_result = "CASE WHEN json_valid(result_json) THEN json_extract(result_json,'$.code') END" if "result_json" in cols else "NULL"
    source_ref = "CASE WHEN json_valid(input_json) THEN json_extract(input_json,'$.sourceTaskRef') END" if "input_json" in cols else "NULL"
    projection = f"""SELECT task_id AS record_key, NULL AS seq, NULL AS event_id, 'deferred_task' AS kind,
        strftime('%Y-%m-%dT%H:%M:%fZ',created_at) AS occurred_at, task_id,result_id,run_id,status AS execution_state,
        CASE receipt_state WHEN 'SUCCEEDED' THEN 'accepted' WHEN 'SILENT' THEN 'silent' WHEN 'REJECTED' THEN 'rejected'
            WHEN 'UNKNOWN' THEN 'unknown' WHEN 'NOT_ATTEMPTED' THEN 'not_started'
            ELSE coalesce({optional('delivery_send_state')},'not_started') END AS send_state,
        CASE WHEN status IN ('queued','running','delivering') THEN 'started' ELSE 'settled' END AS state,
        coalesce({optional('delivery_send_receipt')},receipt_id) AS receipt_id,
        coalesce({optional('delivery_send_reason')},unknown_reason,{reason_result}) AS reason,
        {optional('delivery_action_id')} AS reply_id,{source_ref} AS source_ref FROM deferred_tasks"""
    return True, _select_page(db, projection, where, values, source, filters)


def _events(db, fifo_scope, source, filters):
    if not db:
        return False, []
    where = "scope=?"
    values = [fifo_scope]
    if filters[3]:
        where += " AND task_id=?"; values.append(filters[3])
    projection = """SELECT printf('%020d',seq) AS record_key,seq,event_id,kind,
        strftime('%Y-%m-%dT%H:%M:%fZ',created_at) AS occurred_at,task_id,result_id,run_id,
        execution_state,send_state,state,receipt_id,reconciliation_reason AS reason,NULL AS reply_id,source_ref
        FROM companion_event_fifo"""
    return True, _select_page(db, projection, where, values, source, filters)


def _reply(path, marker, scope, row):
    run_id = _recognized(row["run_id"], UUID)
    send_id = _recognized(row["receipt_id"], SEND_ID)
    if not run_id or not send_id or row["send_state"] != "accepted":
        return None
    table, key, expected = marker
    with _reader(path) as db:
        if db is None or not _columns(db,"visible_agent_actions"):
            return None
        bound = db.execute(f"SELECT value FROM {table} WHERE key=?", (key,)).fetchone()
        if not bound or bound[0] != expected:
            return None
        rows = db.execute("""SELECT a.action_id FROM visible_agent_actions a JOIN visible_agent_runs r
                  ON r.run_id=a.run_id AND r.route=a.route AND r.source=a.source AND r.task_ref=a.task_ref
                  WHERE a.route=? AND a.run_id=? AND a.receipt_id=? AND a.kind='reply' AND a.status='accepted'
                  LIMIT 2""", ("owner" if scope["kind"] == "private" else scope["id"],run_id,send_id)).fetchall()
        return _recognized(rows[0][0], ACTION_ID) if len(rows) == 1 else None


def _related(db, fifo_scope, row):
    if db is None:
        return []
    matches = []
    raw_task = _recognized(row["task_id"], UUID)
    if raw_task:
        source_ref = _recognized(row["source_ref"], re.compile(r"[pn][0-9a-z]{1,40}")) if row["kind"] == "deferred_task" else None
        matches = db.execute("""SELECT seq,event_id,kind FROM companion_event_fifo WHERE scope=? AND
             (task_id=? OR (kind='qq_message' AND source_ref=?)) ORDER BY seq DESC LIMIT 8""",
                             (fifo_scope,raw_task,source_ref)).fetchall()
    elif _recognized(row["run_id"], UUID):
        matches = db.execute("SELECT seq,event_id,kind FROM companion_event_fifo WHERE scope=? AND run_id=? ORDER BY seq DESC LIMIT 8",
                             (fifo_scope,row["run_id"])).fetchall()
    return [{"seq": x[0],"event_id": x[1],"kind": x[2]} for x in matches if x[0] != row["seq"]
            and _recognized(x[1],EVENT_ID) and x[2] in EVENT_KINDS]


def _deliveries(db, row, scope):
    if db is None or not _columns(db,"companion_autonomous_deliveries"):
        return []
    rows = db.execute("""SELECT d.target_kind,d.state,d.reason FROM companion_autonomous_deliveries d JOIN deferred_tasks t
                         ON t.task_id=d.task_id AND t.result_hash=d.artifact_sha256
                         WHERE t.task_id=? AND t.result_id=? AND t.conversation_kind='private'
                         AND t.session_id=? AND t.conversation_id=? AND t.bot_id=?
                         ORDER BY d.target_kind LIMIT 2""",
                      (row["task_id"],row["result_id"],scope["session"],scope["peer"],scope["bot"])).fetchall()
    return [{"target":target,"state":"unknown" if state=="attempted" else state,
             "reason":"attempt_interrupted" if state=="attempted" else _reason(reason)}
            for target,state,reason in rows if target in {"private","qzone"}
            and state in {"pending","attempted","accepted","unknown","unavailable","rejected"}]


def list_logs(project, profile, raw_query, *, now=None):
    try:
        filters = _filters(raw_query, now or datetime.now(timezone.utc))
    except (ValueError, TypeError, OverflowError):
        return 400, {"error": "invalid_request"}
    view, scope_id, _, _, _, _, limit, fingerprint, _ = filters
    scopes = available_scopes(project,profile)
    if scope_id != "all" and scope_id not in scopes:
        return 404, {"error": "scope_not_found"}
    chosen = scopes if scope_id == "all" else {scope_id:scopes[scope_id]}
    if len(chosen) > 80:
        return 400, {"error":"select_log_scope"}
    fifo_file = profile / "qq-worker-state" / "companion-events.sqlite"
    sources = {"events":"not_observed", "tasks":"not_observed"}
    errors = False
    pool = []
    bindings = {}
    deadline = monotonic() + 2.5
    for id_, scope in chosen.items():
        try:
            fifo_scope, tasks_path, actions_path, peer, marker = _binding(scope)
        except (ConfigError,OSError,ValueError):
            errors = True
            continue
        bindings[id_] = (fifo_scope,tasks_path,actions_path,marker)
        for name,prefix,path in (("events","e:",fifo_file),("tasks","t:",tasks_path)):
            source = prefix + id_
            if monotonic() >= deadline:
                errors = True
                sources[name] = "unavailable"
                continue
            try:
                with _reader(path) as db:
                    present, rows = (_events(db,fifo_scope,source,filters) if name=="events"
                                     else _tasks(db,scope,peer,source,filters))
                if present and sources[name] != "unavailable":
                    sources[name] = "available"
                pool.extend(((row["occurred_at"],source,row["record_key"]),id_,row) for row in rows)
            except (OSError,ValueError,sqlite3.Error):
                errors = True
                sources[name] = "unavailable"

    pool.sort(key=lambda record:record[0],reverse=True)
    items = []
    for _,id_,row in pool[:limit]:
        scope = chosen[id_]
        fifo_scope,tasks_path,actions_path,marker = bindings[id_]
        item = {"seq": row["seq"],"event_id": _recognized(row["event_id"],EVENT_ID),
                "kind": row["kind"] if row["kind"] in EVENT_KINDS|{"deferred_task"} else "other_event",
                "scope_id": id_,"scope_label": scope["label"],"occurred_at": row["occurred_at"],
                "task_id": _recognized(row["task_id"],UUID),"result_id": _recognized(row["result_id"],UUID),
                "run_id": _recognized(row["run_id"],UUID),"reply_id": _recognized(row["reply_id"],ACTION_ID),
                "send_id": _recognized(row["receipt_id"],SEND_ID) if row["send_state"]=="accepted" else None,
                "execution_state": row["execution_state"] if row["execution_state"] in EXEC_STATES else NO_DISPLAY,
                "send_state": row["send_state"] if row["send_state"] in SEND_STATES else NO_DISPLAY,
                "outcome": row["outcome"],"reason": _reason(row["reason"]),"deliveries": [],"related": []}
        try:
            if monotonic() >= deadline:
                raise TimeoutError("log_detail_budget")
            if item["reply_id"] is None and item["send_id"] is not None:
                item["reply_id"] = _reply(actions_path,marker,scope,row)
            with _reader(fifo_file) as fifo:
                item["related"] = _related(fifo,fifo_scope,row)
            if item["task_id"] and item["result_id"] and scope["kind"]=="private":
                with _reader(tasks_path) as tasks:
                    item["deliveries"] = _deliveries(tasks,row,scope)
        except (OSError,ValueError,sqlite3.Error):
            errors = True
        items.append(item)
    status = "partial" if errors else "ok" if "available" in sources.values() else "not_observed"
    return 200, {"schema":"nai-admin-logs-v1","view":view,"status":status,"items":items,
                 "next_cursor":_encode_cursor(pool[limit-1][0],fingerprint) if len(pool)>limit else None,
                 "sources":sources,"scopes":[{"id": key,"label": row["label"]} for key,row in scopes.items()]}
