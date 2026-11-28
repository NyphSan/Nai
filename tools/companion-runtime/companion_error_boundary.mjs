// Cross-process projection for the existing Python CLI error contract.
// Keep these allowlists identical to companion_errors.py and the existing
// execution.failure filter in companion_visible_agent.py.
const SAFE_FAILURE_CATEGORIES = new Set([
  'config_unavailable','config_invalid','foreign_session','disabled',
  'capability_evidence_invalid','model_config_invalid','cli_identity_mismatch',
  'input_invalid','history_invalid','context_invalid','context_timeout',
  'context_unavailable','prompt_too_long','environment_unavailable',
  'cli_start_failed','cli_protocol_invalid','cli_output_too_large',
  'unexpected_capability','unexpected_cli_event','cli_turn_failed',
  'model_rerouted','empty_reply','reply_too_long','timeout','cli_failed',
  'cli_incomplete','root_unavailable','native_resume_unavailable','internal_error',
  'agent_task_already_registered','source_recovery_unavailable','source_recovery_exhausted','native_thread_archived',
]);
const SAFE_FAILURE_PHASES = new Set([
  'character_execution','initialize','config/read','thread/start','thread/resume','turn/start',
]);
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

export function safeAgentRunId(value) {
  return typeof value === 'string' && UUID.test(value) ? value : undefined;
}

export function safeModelFailureFields(stdout) {
  if (typeof stdout !== 'string' || stdout.length > 65536) return {};
  let value;
  try { value = JSON.parse(stdout); } catch { return {}; }
  if (!value || typeof value !== 'object' || Array.isArray(value) || value.status !== 'refused') return {};
  const fields = {
    category: SAFE_FAILURE_CATEGORIES.has(value.category) ? value.category : 'internal_error',
  };
  if (SAFE_FAILURE_PHASES.has(value.phase)) fields.phase = value.phase;
  const runId = safeAgentRunId(value.agent_run_id);
  if (runId) fields.agent_run_id = runId;
  return fields;
}
