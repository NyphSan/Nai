import { createHash } from 'node:crypto';

const INTERRUPTED_REASONS = new Set(['claim_interrupted', 'claim_outcome_unknown']);
const ID_RE = /^[1-9]\d*$/;

function digest(value) {
  return createHash('sha256').update(JSON.stringify(value), 'utf8').digest('hex');
}

function privateScope(scope, ownerId) {
  const sessionId = String(scope?.sessionId ?? '').trim();
  const peerId = String(scope?.conversationId ?? scope?.privateId ?? '').trim();
  const botId = String(scope?.botId ?? '').trim();
  const configVersion = String(scope?.configVersion ?? '').trim();
  const kind = scope?.kind ?? scope?.conversationKind;
  return sessionId && ID_RE.test(peerId) && ID_RE.test(botId)
    && peerId === ownerId && kind === 'private'
    && /^[a-f0-9]{64}$/.test(configVersion)
    ? { sessionId, peerId, botId, configVersion }
    : null;
}

function noDeliveryEvidence(task) {
  return task.deliverySendStarted !== true && task.deliveryActionId == null
    && task.deliverySendState == null && task.deliverySendReceipt == null
    && task.receiptId == null && task.receiptState == null && task.deliveryId == null;
}

function resultBoundToTask(result, taskId) {
  if (result?.kind === 'outcome') return true;
  if (result?.kind !== 'text' || typeof result.text !== 'string') return false;
  try {
    const value = JSON.parse(result.text);
    return value && !Array.isArray(value) && typeof value === 'object' && value.taskId === taskId;
  } catch { return false; }
}

function matchesExecutionIdentity(execution, task, scope, ownerId) {
  const source = execution?.source;
  return execution?.taskId === task.taskId && execution?.runId === task.runId
    && execution?.sessionId === scope.sessionId && execution?.botId === scope.botId
    && source?.sourceSenderId === ownerId
    && String(source?.sourceMessageId ?? '') === String(task.input?.sourceMessageId ?? '');
}

function matchesExecution(execution, task, scope, ownerId) {
  return matchesExecutionIdentity(execution, task, scope, ownerId)
    && resultBoundToTask(execution?.result, task.taskId);
}

function preservedNativeIds(execution) {
  if (!execution) return [];
  const lines = [];
  for (const [key, label] of [['nativeThreadId', '原 Codex thread ID'], ['nativeTurnId', '原 Codex turn ID']]) {
    const value = execution[key];
    if (typeof value === 'string' && /^[A-Za-z0-9_-]{1,200}$/.test(value)) lines.push(`${label}：${value}`);
  }
  return lines;
}

function waitingOwnerResult(task, execution = null) {
  const evidence = [`保留原任务编号与 runId：${task.runId}。`,
    '原执行结果缺失、身份不匹配或完整性未能核验。'];
  return { kind: 'text', text: JSON.stringify({
    taskId: task.taskId,
    status: 'waiting_owner',
    summary: '已确认原 worker 执行中断，但没有取得可核验的原 Codex 结果；没有重跑该任务。',
    evidence,
    validation: ['DeferredTaskStore 将原 claim_interrupted 记录按同一任务恢复。', ...preservedNativeIds(execution)],
    next_action: '按原任务编号检查本机执行记录并决定后续处理；不要自动重跑。',
  }) };
}

function uncertainOutcomeForOwner(task, original, execution) {
  const code = typeof original.code === 'string' && /^[a-z][a-z0-9_]{0,79}$/.test(original.code)
    ? original.code : 'uncertain';
  const summary = typeof original.summary === 'string' && original.summary.trim()
    ? original.summary.trim().slice(0, 240) : '原 Codex 执行结果标记为不确定。';
  const effectCertainty = ['not_started', 'completed', 'uncertain'].includes(original.effect_certainty)
    ? original.effect_certainty : 'uncertain';
  return { kind: 'text', text: JSON.stringify({
    taskId: task.taskId,
    status: 'waiting_owner',
    execution_status: 'uncertain',
    summary: '原 Codex 结果仍为不确定状态；已保留原始状态与摘要，不将其改称完成或失败。',
    evidence: [`原结果 code：${code}`, `原结果摘要：${summary}`, `原结果 effect_certainty：${effectCertainty}`],
    validation: ['原任务、runId、主人来源及执行结果完整性已核对；原结果文件保持不变。',
      ...preservedNativeIds(execution)],
    next_action: '检查原任务本机记录及可能影响，再决定后续处理；不要自动重跑。',
  }) };
}

/**
 * Recover only the current owner's interrupted Codex claims in the bound
 * private deferred-task ledger. readExecution must return a result only after
 * its persisted result hash has been verified (the Codex executor reader does
 * this); its task, source, session, bot and run identity are checked again.
 */
export async function recoverCodexTasks({ store, scope, ownerId, readExecution }) {
  if (!store?.db || typeof store.db.prepare !== 'function'
      || typeof store.status !== 'function' || typeof store.reconcile !== 'function'
      || typeof readExecution !== 'function') throw new TypeError('codex_recovery_adapter_invalid');
  const owner = String(ownerId ?? '').trim();
  const bound = privateScope(scope, owner);
  if (!bound) return { scanned: 0, recovered: 0, waitingOwner: 0, skipped: 0,
    taskIds: [], recoveredTaskIds: [], waitingOwnerTaskIds: [], skippedTaskIds: [] };

  // This no-op read asserts that the supplied route is the same ledger identity.
  // Interrupted placeholders are intentionally omitted from resumeCandidates,
  // so enumerate only these exact private-route rows from the existing DB.
  store.resumeCandidates({ scope, limit: 1 });
  const rows = store.db.prepare(`SELECT task_id FROM deferred_tasks
    WHERE session_id=? AND group_id='' AND bot_id=? AND config_version=?
      AND conversation_kind='private' AND conversation_id=? AND status='unknown'
      AND unknown_reason IN ('claim_interrupted','claim_outcome_unknown')
    ORDER BY created_at,task_id`).all(bound.sessionId, bound.botId, bound.configVersion, bound.peerId);

  const report = { scanned: 0, recovered: 0, waitingOwner: 0, skipped: 0,
    taskIds: [], recoveredTaskIds: [], waitingOwnerTaskIds: [], skippedTaskIds: [] };
  for (const row of rows) {
    const task = store.status(row.task_id, { scope });
    if (!task || task.status !== 'unknown' || !INTERRUPTED_REASONS.has(task.unknownReason)
        || task.input?.capability !== 'codex_engineering'
        || task.input?.sourceSenderId !== owner || !task.input?.sourceMessageId
        || !noDeliveryEvidence(task)) continue;
    report.scanned++;
    report.taskIds.push(task.taskId);

    let execution = null;
    try { execution = await readExecution({ taskId: task.taskId, task, scope: bound, ownerId: owner }); }
    catch { /* Missing or unreadable execution data leaves an owner-review result. */ }

    const executionIdentityMatches = matchesExecutionIdentity(execution, task, bound, owner);
    const found = matchesExecution(execution, task, bound, owner);
    const uncertainNativeOutcome = found && execution.result.kind === 'outcome'
      && execution.result.outcome === 'uncertain';
    const reconcile = result => store.reconcile(task.taskId, { scope, decision: 'existing_result_found',
      evidenceId: `codex-recovery:${task.taskId}:${task.runId}:${digest(result)}`,
      resultId: `codex-recovered:${task.taskId}`, result });
    let recovered = false;
    if (found) {
      const resultToPersist = uncertainNativeOutcome
        ? uncertainOutcomeForOwner(task, execution.result, execution) : execution.result;
      try { reconcile(resultToPersist); recovered = true; }
      catch { /* A result rejected by the original ledger is not complete enough to expose. */ }
    }
    if (recovered && !uncertainNativeOutcome) {
      report.recovered++;
      report.recoveredTaskIds.push(task.taskId);
      continue;
    }
    if (recovered && uncertainNativeOutcome) {
      report.waitingOwner++;
      report.waitingOwnerTaskIds.push(task.taskId);
      continue;
    }
    try {
      reconcile(waitingOwnerResult(task, executionIdentityMatches ? execution : null));
      report.waitingOwner++;
      report.waitingOwnerTaskIds.push(task.taskId);
    } catch {
      report.skipped++;
      report.skippedTaskIds.push(task.taskId);
    }
  }
  return report;
}
