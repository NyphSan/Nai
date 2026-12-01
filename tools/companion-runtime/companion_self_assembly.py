"""Persist exact self-context assembly against its owning source catalog."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from companion_dialogue_prompt import acquired_self_assembly
import companion_growth_store as growth
import companion_learning_usage as usage
import companion_persona_self as persona_self


def record_self_assembly(root, scope, request_id, dialogue_state, prompt, *, situation=None):
    """Record assembled refs in-place, including trusted cross-scope sources.

    The public receipt contains only state ids and revisions. Source roots and
    scope identities stay host-side; a cross-scope event uses a target-bound
    digest request id so it cannot be replayed as another route's usage.
    """
    receipt = acquired_self_assembly(dialogue_state, prompt)
    if receipt.get("status") != "assembled":
        return {**receipt, "receipt_persisted": False}
    resolved = persona_self.resolve_persona_self_sources(
        root, scope, receipt["refs"], situation)
    if resolved.get("status") != "ok":
        return {**receipt, "receipt_persisted": False,
                "recording_status": resolved.get("status", "unavailable")}

    connections: dict[str, sqlite3.Connection] = {}
    savepoint = "self_assembly"
    try:
        # Open and validate every involved DB before writing any receipt.
        for binding in resolved["bindings"]:
            root_path = str(Path(binding["root"]).resolve(strict=True))
            if root_path not in connections:
                connections[root_path] = growth.open_growth_store(root_path)
        for connection in connections.values():
            connection.execute(f"SAVEPOINT {savepoint}")
        for binding in resolved["bindings"]:
            source_root = str(Path(binding["root"]).resolve(strict=True))
            connection = connections[source_root]
            current = growth.get_candidate(connection, binding["source_scope"],
                binding["state_id"], read_only=True)
            if (not current or current.get("kind") != "acquired_self"
                    or current.get("revision") != binding["revision"]
                    or current.get("state") not in {"trial", "retained"}
                    or current.get("review_required")):
                raise growth.GrowthStoreError("self_assembly_revision_changed")
            source_request_id = (persona_self.shared_request_id(scope, request_id)
                                 if binding["shared"] else request_id)
            usage.record_context(connection, binding["source_scope"], candidate_id=binding["state_id"],
                                 revision=binding["revision"], request_id=source_request_id,
                                 stage="prompt_assembled")
        for connection in connections.values():
            connection.execute(f"RELEASE {savepoint}")
        return {**receipt, "receipt_persisted": True}
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        for connection in connections.values():
            try:
                connection.execute(f"ROLLBACK TO {savepoint}")
                connection.execute(f"RELEASE {savepoint}")
            except sqlite3.Error:
                pass
        return {**receipt, "receipt_persisted": False, "recording_status": "unavailable"}
    finally:
        for connection in connections.values():
            connection.close()
