"""Trial, pause, and withdrawal API for owner feedback in one companion scope."""

from pathlib import Path
import sqlite3
import sys


def trials(project, root, scope, payload=None):
    runtime = str(Path(project) / "tools/companion-runtime")
    if runtime not in sys.path:
        sys.path.insert(0, runtime)
    import companion_growth_trial as store
    from companion_growth_store import GrowthStoreError

    try:
        if payload is None:
            rows = store.list_trials(root, scope)
            for row in rows:
                row["assemblies"] = store.list_trial_assemblies(root, scope, row["feedback_id"])
            return 200, {"status": "ok", "trials": rows}
        result = store.set_trial(root, scope, payload)
        return 200, {"status": "ok", "trial": result}
    except GrowthStoreError as error:
        code = str(error)
        return (409 if code in {"trial_revision_conflict", "feedback_revision_conflict"} else 400), {"error": code}
    except (OSError, RuntimeError, sqlite3.Error):
        return 503, {"error": "trial_unavailable"}
