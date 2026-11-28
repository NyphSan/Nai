const SAFE_STATUSES = new Set(['completed', 'failed', 'refused', 'waiting_owner', 'uncertain', 'cancelled']);
const MAX_MESSAGE_CHARS = 5000;
const SAFE_OBJECT_FIELDS = new Set(['summary', 'finding', 'conclusion', 'observation', 'label', 'status']);
const STATUS_LABELS = new Map([
  ['completed', '已完成'], ['failed', '执行失败'], ['refused', '未执行（拒绝）'],
  ['waiting_owner', '等待主人决定'], ['uncertain', '执行结果未能确认'], ['cancelled', '已取消'],
]);

function validId(value, max = 200) {
  return typeof value === 'string' && value.trim().length > 0
    && value.length <= max && !/[\u0000-\u001f]/.test(value);
}

function safeLine(value, max = 260) {
  if (typeof value !== 'string') return null;
  const text = value.replace(/[\u0000-\u001f\u007f-\u009f]/g, ' ').replace(/\s+/g, ' ').trim();
  if (!text) return null;
  if (/(?:\b(?:api[_ -]?key|secret|password|authorization|cookie|access[_ -]?token)\b|bearer\s+\S+|sk-[A-Za-z0-9_-]{8,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)/i.test(text)) return null;
  if (/```|`|(?:^|\s)(?:\$\s|>\s|PS\s*>\s)|\b(?:npm|npx|node|python|powershell|curl|wget|git)\s+(?:run|install|test|exec|--)/i.test(text)) return null;
  if (/(?:[A-Za-z]:\\|\\\\[^\s]+|\b\/home\/|\b\/Users\/|\b\/tmp\/|\bhttps?:\/\/)/i.test(text)) return null;
  if (/(?:"[^"\n]{12,}"|“[^”\n]{12,}”|'[^'\n]{12,}')/.test(text)
      || /(?:原文|源正文|消息正文|私聊正文).{0,8}[“"'‘].{1,}/.test(text)) return null;
  if ((text.match(/["“”'‘’]/g) || []).length >= 4) return null;
  return text.length > max ? `${text.slice(0, max - 1).trimEnd()}…` : text;
}

function collectSafeLines(value, { maxItems = 3, maxChars = 260 } = {}) {
  const found = [];
  const visit = item => {
    if (found.length >= maxItems) return;
    if (typeof item === 'string') {
      const clean = safeLine(item, maxChars);
      if (clean) found.push(clean);
    } else if (Array.isArray(item)) {
      for (const child of item) visit(child);
    } else if (item && typeof item === 'object') {
      for (const [key, child] of Object.entries(item)) {
        if (SAFE_OBJECT_FIELDS.has(key)) visit(child);
      }
    }
  };
  visit(value);
  return [...new Set(found)];
}

function outcomeView(task, result) {
  if (result?.kind === 'outcome'
      && ['failed', 'refused', 'uncertain', 'cancelled'].includes(result.outcome)
      && typeof result.summary === 'string' && result.summary.trim()) {
    return { taskId: task.taskId, status: result.outcome, summary: result.summary,
      evidence: result.evidence ?? [], validation: result.validation ?? [], next_action: result.next_action ?? null,
      effect_certainty: result.effect_certainty ?? null };
  }
  if (result?.kind === 'text') {
    let parsed;
    try { parsed = JSON.parse(result.text); }
    catch { throw new Error('codex_result_invalid'); }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)
        || parsed.taskId !== task.taskId || !SAFE_STATUSES.has(parsed.status)
        || typeof parsed.summary !== 'string' || !parsed.summary.trim()
        || !Object.hasOwn(parsed, 'evidence') || !Object.hasOwn(parsed, 'validation')
        || !Object.hasOwn(parsed, 'next_action')) throw new Error('codex_result_invalid');
    return parsed;
  }
  throw new Error('codex_result_invalid');
}

function resultText({ task, result }) {
  const view = outcomeView(task, result);
  const taskLabel = `C-${task.taskId}`;
  const summary = safeLine(view.summary, 1100)
    ?? '结果已保存在本机任务记录；摘要不适合直接回传，请按编号查询。';
  const evidence = collectSafeLines(view.evidence);
  const validation = collectSafeLines(view.validation);
  const next = collectSafeLines(view.next_action, { maxItems: 1, maxChars: 420 });
  const lines = [
    `Codex 任务 ${taskLabel}`,
    `状态：${STATUS_LABELS.get(view.status)}`,
    `结论：${summary}`,
  ];
  if (view.status === 'uncertain' || view.effect_certainty === 'uncertain') {
    lines.push('说明：执行影响尚未确认，请按编号查询本机记录后再决定是否继续。');
  }
  lines.push(`依据：${evidence.length ? evidence.join('；') : '本次结果未提供可安全展示的依据摘要。'}`);
  lines.push(`验证：${validation.length ? validation.join('；') : '本次结果未提供可安全展示的验证摘要。'}`);
  lines.push(`下一步：${next[0] ?? '无额外动作。'}`);
  let text = lines.join('\n');
  if (text.length > MAX_MESSAGE_CHARS) {
    text = `${text.slice(0, MAX_MESSAGE_CHARS - 80).trimEnd()}…\n详情：完整结果保存在本机任务记录，可按编号 C-${task.taskId} 查询。`;
  }
  return text;
}

function receiptState(value) {
  return value?.status === 'accepted' && validId(value.receiptId, 500)
    ? { status: 'accepted', receiptId: value.receiptId }
    : value?.status === 'rejected'
      ? { status: 'rejected', reason: value.reason }
      : { status: 'unknown' };
}

/**
 * Adapt an original private sendReply callback to a task-result-only sender.
 * The deferred task ledger remains the source of task/result identity and
 * `consumeReadyDeferred` remains responsible for durable receipt projection.
 */
export function createCodexResultDelivery({ sessionId, peerId, botId, send, current = () => true }) {
  if (!validId(sessionId) || !validId(peerId, 100) || !/^[1-9]\d*$/.test(peerId)
      || !/^[1-9]\d*$/.test(botId) || typeof send !== 'function'
      || typeof current !== 'function') throw new TypeError('codex_return_configuration_invalid');

  return async function deliverCodexResult(payload) {
    const task = payload?.task;
    const input = task?.input;
    const bound = task?.sessionId === sessionId && task?.conversationKind === 'private'
      && task?.conversationId === peerId && task?.botId === botId
      && input?.capability === 'codex_engineering'
      && input?.sourceSenderId === peerId && validId(input?.sourceMessageId, 200);
    if (!bound || payload?.sessionId !== sessionId || payload?.conversationKind !== 'private'
        || payload?.conversationId !== peerId || payload?.botId !== botId
        || !validId(task?.taskId) || !validId(payload?.deliveryId)) {
      return { status: 'rejected', role_consumed: true, reason: 'source_scope_mismatch' };
    }

    let text;
    try { text = resultText({ task, result: payload.result }); }
    catch { return { status: 'rejected', role_consumed: true, reason: 'codex_result_invalid' }; }

    if (!current()) return { status: 'not_attempted', role_consumed: false };
    const actionId = `codex-return:${task.taskId}:${payload.deliveryId}`;
    if (typeof payload.startSend !== 'function' || payload.startSend(actionId) !== true) {
      return { status: 'not_attempted', role_consumed: false };
    }

    let receipt;
    try {
      receipt = receiptState(await send({ sessionId, peerId, botId, text,
        taskId: task.taskId, deliveryId: payload.deliveryId, actionId }));
    } catch {
      receipt = { status: 'unknown' };
    }

    if (typeof payload.recordSend === 'function') {
      if (receipt.status === 'accepted') {
        payload.recordSend(actionId, 'accepted', receipt.receiptId);
      } else if (receipt.status === 'rejected') {
        payload.recordSend(actionId, 'rejected', null, 'send_rejected');
      } else {
        payload.recordSend(actionId, 'unconfirmed', null, 'send_unknown');
      }
    }
    return receipt.status === 'accepted'
      ? { status: 'accepted', receiptId: receipt.receiptId, role_consumed: true }
      : receipt.status === 'rejected'
        ? { status: 'rejected', role_consumed: true, reason: receipt.reason }
        : { status: 'unknown', role_consumed: true };
  };
}
