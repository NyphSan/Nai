"""Shared safe error identity for CLI entry points and imported transports."""

import re
import uuid

SAFE_FAILURE_CATEGORIES = {
    "config_unavailable", "config_invalid", "foreign_session", "disabled",
    "capability_evidence_invalid", "model_config_invalid", "cli_identity_mismatch",
    "input_invalid", "history_invalid", "context_invalid", "context_timeout",
    "context_unavailable", "prompt_too_long", "environment_unavailable",
    "cli_start_failed", "cli_protocol_invalid", "cli_output_too_large",
    "unexpected_capability", "unexpected_cli_event", "cli_turn_failed",
    "model_rerouted", "empty_reply", "reply_too_long", "timeout", "cli_failed",
    "cli_incomplete", "root_unavailable", "native_resume_unavailable", "internal_error",
    "agent_task_already_registered", "source_recovery_unavailable", "source_recovery_exhausted",
    "native_thread_archived",
}

# Keep this equal to the existing execution.failure phase whitelist in
# companion_visible_agent.py. Tests guard the two allowlists from drifting.
SAFE_FAILURE_PHASES = {
    "character_execution", "initialize", "config/read", "thread/start",
    "thread/resume", "turn/start",
}
_CANONICAL_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")


def safe_cli_failure_payload(error: BaseException | None) -> dict[str, str]:
    """Serialize only the established safe CLI error metadata allowlist."""
    category = getattr(error, "category", None)
    payload = {"status": "refused", "category": category if isinstance(category, str) and category in SAFE_FAILURE_CATEGORIES else "internal_error"}
    phase = getattr(error, "phase", None)
    if isinstance(phase, str) and phase in SAFE_FAILURE_PHASES:
        payload["phase"] = phase
    run_id = getattr(error, "agent_run_id", None)
    if isinstance(run_id, str) and _CANONICAL_UUID.fullmatch(run_id):
        try:
            if str(uuid.UUID(run_id)) == run_id:
                payload["agent_run_id"] = run_id
        except ValueError:
            pass
    return payload


class SafeFailure(Exception):
    def __init__(self, category: str):
        safe_category = category if isinstance(category, str) and category in SAFE_FAILURE_CATEGORIES else "internal_error"
        super().__init__(safe_category)
        self.category = safe_category


