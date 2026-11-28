"""Record the internal worker's terminal outcome against its original dice event."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3


def record(root, scope, event_id, result):
    if (not isinstance(event_id, str) or not re.fullmatch(r"mood-dice:[a-f0-9-]{36}", event_id)
            or scope.get("kind") != "private"):
        return False
    status = result.get("status")
    if status not in {"no_work", "paused", "completed", "failed", "superseded"}:
        return False
    reason = result.get("reason")
    if reason not in {"no_ready_verified_item", "wake_learning_unavailable", "source_or_control_changed",
                      "cross_scope_result_unavailable"}:
        reason = None
    kind = result.get("action_kind")
    if kind not in {"public_read", "link_discovery", "question_clue_review", "question_revisit", "trial_reconcile"}:
        kind = None
    key = "private-internal:{sessionId}:{conversationId}:{botId}".format(**scope)
    path = Path(root) / "qq-worker-state" / "companion-events.sqlite"
    if not path.is_file() or path.is_symlink() or path.parent.is_symlink():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        match = db.execute("""SELECT 1 FROM companion_event_fifo AS e
            JOIN companion_mood_dice AS d ON e.event_id=d.event_id
            WHERE e.event_id=? AND e.scope=? AND e.kind='mood_wake' AND d.persona_id='nai'
              AND e.event_id='mood-dice:'||d.dice_id""", (event_id, key)).fetchone()
        if not match:
            return False
        db.execute("""CREATE TABLE IF NOT EXISTS companion_wake_internal_results(
            event_id TEXT PRIMARY KEY, status TEXT NOT NULL, reason TEXT,
            action_kind TEXT, finished_at TEXT NOT NULL)""")
        db.execute("""INSERT INTO companion_wake_internal_results
            (event_id,status,reason,action_kind,finished_at) VALUES (?,?,?,?,?)
            ON CONFLICT(event_id) DO NOTHING""",
                   (event_id, status, reason, kind, datetime.now(timezone.utc).isoformat()))
        return True
