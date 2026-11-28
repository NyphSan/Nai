"""Owner feedback bound to existing authorized conversation records."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys


def _source(root, scope, source):
    if not isinstance(source, dict) or set(source) != {"run_id"}:
        raise ValueError("source_invalid")
    run = source["run_id"]
    if not isinstance(run, str) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", run):
        raise ValueError("source_invalid")
    root = Path(root).resolve(strict=True)
    if scope["kind"] == "private":
        database = root / "qq-worker-state" / "accepted-ledger.sqlite"
        source_kind = "qq_private"
        meta_table, meta_key, meta_value = "ledger_meta", "thread_id", scope["sessionId"]
    else:
        identity = hashlib.sha256(json.dumps({
            "sessionId": scope["sessionId"], "groupId": scope["conversationId"],
            "botId": scope["botId"], "accountId": scope["botId"]
        }, separators=(",", ":")).encode()).hexdigest()
        database = root / "qq-group-worker-state" / f"terminal-{identity}.sqlite"
        source_kind = "qq_group"
        meta_table, meta_key, meta_value = "terminal_meta", "identity", identity
    if not database.is_file() or database.resolve() != database.absolute():
        raise ValueError("source_unavailable")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        verified = db.execute(f"SELECT value FROM {meta_table} WHERE key=?", (meta_key,)).fetchone()
        if not verified or verified[0] != meta_value:
            raise ValueError("source_scope_mismatch")
        row = db.execute(
            "SELECT task_ref,status,delivery_status,created_at FROM visible_agent_runs "
            "WHERE run_id=? AND source=?", (run, source_kind)).fetchone()
        if not row or row[1] not in {"completed", "silent", "failed"}:
            raise ValueError("source_unavailable")
        actions = db.execute(
            "SELECT receipt_id FROM visible_agent_actions WHERE run_id=? AND kind='reply' "
            "AND status='accepted' ORDER BY updated_at LIMIT 3", (run,)).fetchall()
    return {"run_id": run, "source_ref": row[0], "execution_status": row[1],
            "delivery_status": row[2], "occurred_at": row[3],
            "reply_receipts": [item[0] for item in actions if item[0] is not None]}


def feedback(project, root, scope, payload=None):
    runtime = str(Path(project) / "tools/companion-runtime")
    if runtime not in sys.path:
        sys.path.insert(0, runtime)
    import companion_growth_feedback as store
    from companion_growth_store import GrowthStoreError

    try:
        if payload is None:
            return 200, {"status": "ok", "feedback": store.list_feedback(root, scope)}
        result = store.save_feedback(root, scope, payload, lambda source: _source(root, scope, source))
        return 200, result
    except GrowthStoreError as error:
        return (409 if str(error) == "revision_conflict" else 400), {"error": str(error)}
    except ValueError as error:
        return 400, {"error": str(error)}
    except (OSError, sqlite3.Error):
        return 503, {"error": "feedback_unavailable"}
