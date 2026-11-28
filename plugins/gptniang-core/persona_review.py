"""Owner endpoint for scope-bound behavior review and blinded prompt comparisons."""
from pathlib import Path
import sqlite3
import sys


def review(project, root, scope, payload=None):
    runtime = str(Path(project) / "tools/companion-runtime")
    if runtime not in sys.path:
        sys.path.insert(0, runtime)
    import companion_growth_review as store
    from companion_growth_store import GrowthStoreError

    try:
        if payload is None:
            return 200, {"status": "ok", "items": store.list_reviews(root, scope)}
        if not isinstance(payload, dict) or not isinstance(payload.get("action"), str):
            return 400, {"error": "review_payload_invalid"}
        action = payload["action"]
        data = {key: value for key, value in payload.items() if key != "action"}
        if action == "observe":
            from persona_feedback import _source
            result = store.observe(root, scope, data, lambda source: _source(root, scope, source))
        elif action == "compare":
            import companion_growth_review_compare as compare
            result = store.create_comparison(root, scope, data, compare.run_comparison)
        elif action == "reveal":
            result = store.reveal(root, scope, data)
        elif action == "evaluate":
            result = store.evaluate(root, scope, data)
        elif action == "finish":
            result = store.finish(root, scope, data)
        elif action == "rebase":
            result = store.rebase(root, scope, data)
        else:
            return 400, {"error": "review_action_invalid"}
        return 200, {"status": "ok", "result": result}
    except GrowthStoreError as error:
        code = str(error)
        conflicts = {"feedback_revision_conflict", "review_revision_conflict", "review_ended",
                     "comparison_already_evaluated", "review_not_stale", "request_id_conflict",
                     "review_stale_rebase_required", "comparison_context_changed"}
        return (409 if code in conflicts else 400), {"error": code}
    except ValueError as error:
        return 400, {"error": str(error)}
    except (OSError, RuntimeError, sqlite3.Error):
        return 503, {"error": "review_unavailable"}
