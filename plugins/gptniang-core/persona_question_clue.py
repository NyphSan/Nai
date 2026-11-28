"""Owner-authenticated panel adapter; caller resolves an existing bound route."""
from pathlib import Path
import sys


def question_clues(project, root, scope, question_id, revision, payload=None):
    path = str(Path(project) / "tools" / "companion-runtime")
    if path not in sys.path:
        sys.path.insert(0, path)
    import companion_question_clues as clues
    try:
        saved = None
        if payload is not None:
            if not isinstance(payload, dict) or set(payload) != {"text", "request_id"}:
                raise ValueError("clue_payload_invalid")
            saved = clues.save_clue(root, scope, question_id, revision, payload["text"], payload["request_id"])
        items = clues.list_clues(root, scope, question_id, revision)
        return 200, {"status": saved["status"] if saved else "ok", "clues": items,
                     **({"clue_id": saved["clue_id"]} if saved else {})}
    except ValueError as error:
        reason = str(error)
        return (409 if reason in {"question_revision_conflict", "clue_request_conflict", "question_not_open",
                                  "clue_limit_reached"} else 404 if reason == "question_not_found" else 400), {
                "status": "rejected", "reason": reason}
