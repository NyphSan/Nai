// Natural-language QQ intake for explicitly delegated local Codex work.
// The host supplies the original inbound identity; routing and owner identity
// are read from the current binding and never selected by request text.
const ID_MENTION = /(?:C-)?([0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})/i;

const QUERY_CUES = /(?:查到哪(?:了|一步)?|查(?:一下|一查)?(?:本地\s*Codex|本机\s*Codex|这单|那单|这个任务|那项任务).{0,12}(?:进度|状态|结果|到哪(?:了|一步)?)|(?:本地\s*Codex|本机\s*Codex|这单|那单|这个任务|那项任务).{0,10}(?:进度|状态|结果)(?:如何|怎样|呢|怎么样)?)/i;
const EXPLICIT_CODEX = /(?:本地|本机|电脑上|本地的|本机的)\s*Codex|Codex\s*(?:本地|本机)/i;
const DELEGATION = /(?:交给|派给|让|请|用|调用|让本地|让本机|安排)\s*(?:我)?\s*(?:的)?\s*(?:(?:本地|本机|电脑上)\s*)?Codex|(?:本地|本机)\s*Codex\s*(?:来|帮我|替我|去)?\s*(?:处理|执行|实现|修复|检查|分析|调查|完成|做|改|写|查)/i;
const WORK_VERB = /(?:处理|执行|实现|修复|检查|查|分析|调查|完成|做|改|写|排查|整理|验证|任务)/i;
const NEGATED = /(?:不要|别|不必|不用|无需|不是|并非|暂时不|先别|拒绝|取消|停止).{0,24}(?:Codex|派单|派给|交给)|(?:Codex|派单|派给|交给).{0,24}(?:不要|别|不必|不用|无需|不是|取消|停止)/i;
const QUERY_NEGATED = /(?:不(?:用|要|必|需|想)?|别|不要|暂时不|先不).{0,10}(?:查|查询).{0,10}(?:进度|状态|结果|到哪)|(?:查|查询).{0,10}(?:进度|状态|结果).{0,10}(?:不用|不要|不必|无需|先等|等结果)/i;
const REPORTING = /(?:他说|她说|有人说|刚才说|原话|举例|例如|别人提到|转述)/i;

function text(value) { return typeof value === 'string' ? value.trim() : ''; }
function idValue(value) { return (typeof value === 'string' || typeof value === 'number') ? String(value).trim() : ''; }

function outsideQuotedText(value) {
  return value.replace(/“[^”]*”|「[^」]*」|『[^』]*』|《[^》]*》|"[^"\n]*"|'[^'\n]*'|`[^`\n]*`/g, ' ')
    .replace(/\s+/g, ' ').trim();
}

export function classifyCodexIntent(rawText) {
  const value = text(rawText);
  if (!value) return { kind: 'ignore', reason: 'empty' };
  const outer = outsideQuotedText(value);
  if (!outer) return { kind: 'ignore', reason: 'quoted_only' };
  if (NEGATED.test(outer) || QUERY_NEGATED.test(outer))
    return { kind: 'ignore', reason: 'negated_or_reported' };
  const reportingAt = outer.search(REPORTING);
  const delegationAt = outer.search(DELEGATION);
  if (reportingAt >= 0 && (delegationAt < 0 || reportingAt < delegationAt))
    return { kind: 'ignore', reason: 'reported_without_outer_command' };
  const mentionedId = outer.match(ID_MENTION)?.[1] ?? null;
  if (mentionedId && (QUERY_CUES.test(outer) || /(?:查|查询)/i.test(outer)
      || outer.replace(/^C-/i, '').toLowerCase() === mentionedId.toLowerCase()))
    return { kind: 'query', taskId: mentionedId.toLowerCase() };
  if (!EXPLICIT_CODEX.test(outer) || !DELEGATION.test(outer) || !WORK_VERB.test(outer))
    return QUERY_CUES.test(outer) ? { kind: 'query', taskId: null }
      : { kind: 'ignore', reason: 'no_explicit_local_codex_delegation' };
  return { kind: 'submit' };
}

function safeSame(left, right) { return typeof left === 'string' && typeof right === 'string' && left === right; }

function routeParts(route) {
  const kind = route?.kind ?? route?.conversationKind;
  const conversationId = idValue(route?.conversationId ?? route?.privateId ?? route?.groupId);
  return { kind, conversationId, sessionId: text(route?.sessionId), botId: idValue(route?.botId) };
}

function verifyInbound(inbound, route, ownerSenderId) {
  if (!inbound || typeof inbound !== 'object') return { ok: false, reason: 'inbound_invalid' };
  const bound = routeParts(route);
  if (bound.kind !== 'private' || !bound.sessionId || !bound.conversationId || !bound.botId
      || route?.enabled !== true || route?.paused !== false || route?.authorized !== true)
    return { ok: false, reason: 'bound_private_route_unavailable' };
  if (!safeSame(idValue(inbound.senderId), idValue(ownerSenderId))
      || !safeSame(text(inbound.sessionId), bound.sessionId)
      || !safeSame(idValue(inbound.botId), bound.botId)
      || (inbound.conversationKind !== undefined && inbound.conversationKind !== 'private')
      || (inbound.conversationId !== undefined && !safeSame(idValue(inbound.conversationId), bound.conversationId)))
    return { ok: false, reason: 'inbound_scope_mismatch' };
  if (!text(inbound.sourceMessageId) || !text(inbound.sourceTaskRef))
    return { ok: false, reason: 'source_identity_missing' };
  return { ok: true, route: { ...route, kind: 'private', conversationId: bound.conversationId }, ownerSenderId: idValue(ownerSenderId) };
}

function readOwnerTasks(store, route, senderId) {
  if (!store?.db || typeof store.db.prepare !== 'function') throw new Error('deferred_store_read_unavailable');
  const { sessionId, botId, conversationId } = routeParts(route);
  const rows = store.db.prepare(`SELECT task_id,request_id,status,result_json,unknown_reason,created_at,updated_at,input_json
    FROM deferred_tasks
    WHERE session_id=? AND bot_id=? AND conversation_kind='private' AND conversation_id=?
    ORDER BY created_at DESC,task_id DESC`).all(sessionId, botId, conversationId);
  return rows.flatMap(row => {
    let input;
    try { input = JSON.parse(row.input_json); } catch { return []; }
    if (input?.capability !== 'codex_engineering' || input?.sourceSenderId !== senderId) return [];
    return [{ taskId: row.task_id, requestId: row.request_id, status: row.status,
      result: row.result_json ? JSON.parse(row.result_json) : null, unknownReason: row.unknown_reason,
      createdAt: row.created_at, updatedAt: row.updated_at, input }];
  });
}

function summarizeRecord(record, execution = null) {
  const id = record.taskId;
  const code = `C-${id}`;
  const executionStatus = text(execution?.status).toLowerCase();
  const executionResult = execution?.result;
  const executionPayload = decodeExecutionPayload(executionResult, id);
  const executionResultStatus = text(executionPayload?.status ?? executionPayload?.outcome ?? executionResult?.status).toLowerCase();
  const terminalFailure = record.status === 'failed' || record.status === 'unknown'
    || ['failed', 'unknown', 'interrupted'].includes(executionStatus)
    || ['failed', 'unknown', 'interrupted'].includes(executionResultStatus);
  if (terminalFailure) {
    const detail = text(executionPayload?.summary ?? executionResult?.summary ?? executionResult?.text ?? record.result?.summary ?? record.result?.text);
    return `任务 ${code}：已失败或结果待核实${detail ? `；${detail}` : '。'}`;
  }
  if (record.status === 'cancelled' || executionStatus === 'cancelled') return `任务 ${code}：已取消。`;
  const waiting = ['waiting', 'waiting_owner', 'needs_owner', 'blocked'].includes(executionStatus)
    || ['waiting', 'waiting_owner', 'needs_owner', 'blocked'].includes(executionResultStatus);
  if (waiting || execution?.wait) {
    const wait = execution?.wait ?? executionPayload?.wait ?? executionResult?.wait ?? executionResult;
    const detail = typeof wait === 'string' ? wait : text(wait?.reason ?? wait?.summary ?? wait?.condition);
    return `任务 ${code}：正在等待${detail ? `：${detail}` : '主人处理或提供条件'}。`;
  }
  if (['completed', 'ready', 'delivered', 'succeeded'].includes(executionStatus)
      || ['completed', 'ready', 'delivered', 'succeeded'].includes(executionResultStatus)
      || ['ready', 'delivered'].includes(record.status)) {
    const result = executionPayload ?? executionResult ?? record.result;
    const detail = typeof result === 'string' ? result : text(result?.summary ?? result?.text ?? result?.code);
    return `任务 ${code}：已完成${detail ? `；${detail}` : '。'}`;
  }
  const commandCompleted = [...(Array.isArray(execution?.events) ? execution.events : [])].reverse()
    .find(event => event?.item_type === 'command_execution' && event?.type === 'item.completed' && Number.isInteger(event.exit_code));
  if (commandCompleted) {
    return commandCompleted.exit_code === 0
      ? `任务 ${code}：最近一次本机命令检查已结束，退出码 0；任务仍在执行。`
      : `任务 ${code}：最近一次本机命令检查以退出码 ${commandCompleted.exit_code} 结束；任务结果仍待核实。`;
  }
  const suppliedEvent = execution?.actual_event;
  if (suppliedEvent) {
    const detail = typeof suppliedEvent === 'string' ? suppliedEvent : text(suppliedEvent.summary ?? suppliedEvent.message ?? suppliedEvent.name);
    if (detail) return `任务 ${code}：最近实际进度：${detail}。`;
  }
  if (['running', 'claimed'].includes(executionStatus))
    return `任务 ${code}：本机 Codex 正在处理；尚无可核实的命令检查结果。`;
  if (record.status === 'pending') return `任务 ${code}：已登记，等待执行。`;
  if (record.status === 'claimed') return `任务 ${code}：已开始执行，尚无新的实际进度事件。`;
  if (record.result || executionResult) {
    const result = executionResult ?? record.result;
    const detail = typeof result === 'string' ? result : text(result?.summary ?? result?.text ?? result?.code);
    return `任务 ${code}：任务已有持久结果${detail ? `；${detail}` : '。'}`;
  }
  return `任务 ${code}：状态为 ${record.status}。`;
}

function decodeExecutionPayload(result, taskId) {
  if (!result || typeof result !== 'object') return null;
  if (typeof result.summary === 'string') return result;
  if (typeof result.text !== 'string') return result;
  try {
    const decoded = JSON.parse(result.text);
    if (decoded && decoded.taskId === taskId && typeof decoded.summary === 'string') return decoded;
  } catch {}
  return result;
}

function extractQueryId(value) {
  const match = value.match(ID_MENTION);
  return match?.[1]?.toLowerCase() ?? null;
}

export function createCodexIntakeFacade({ runtime, store, getBoundRoute, getBoundOwnerSenderId, readExecution = null }) {
  if (!runtime || typeof runtime.start !== 'function') throw new TypeError('codex_runtime_unavailable');
  if (!store?.db || typeof store.db.prepare !== 'function') throw new TypeError('deferred_store_read_unavailable');
  if (typeof getBoundRoute !== 'function' || typeof getBoundOwnerSenderId !== 'function')
    throw new TypeError('owner_binding_provider_required');
  if (readExecution !== null && typeof readExecution !== 'function') throw new TypeError('execution_reader_invalid');

  return Object.freeze({
    async handle(inbound) {
      const intent = classifyCodexIntent(inbound?.text);
      if (intent.kind === 'ignore') return { action: 'ignore', replyText: null, reason: intent.reason };
      const route = await getBoundRoute();
      const ownerSenderId = await getBoundOwnerSenderId();
      const verified = verifyInbound(inbound, route, ownerSenderId);
      if (!verified.ok) return { action: 'refused', replyText: null, reason: verified.reason };

      if (intent.kind === 'submit') {
        const sourceTaskRef = text(inbound.sourceTaskRef);
        if (sourceTaskRef.length > 194) return { action: 'refused', replyText: null, reason: 'source_identity_too_long' };
        const started = await runtime.start({
          capability: 'codex_engineering', request: text(inbound.text), sourceTaskRef,
          sourceSenderId: verified.ownerSenderId, sourceMessageId: text(inbound.sourceMessageId),
          actionId: `codex:${sourceTaskRef}`,
        });
        if (!started?.task_id) return { action: 'refused', replyText: '这条任务目前无法登记到本机 Codex。', reason: started?.reason ?? started?.status ?? 'task_not_created' };
        const taskId = started.task_id;
        const queued = ['queued', 'pending', 'claimed'].includes(started.status);
        const completed = started.status === 'completed';
        const replyText = completed
          ? `这条任务已有记录，编号 C-${taskId}，当前状态：已完成。`
          : queued ? `收到，我已登记给本机 Codex，编号 C-${taskId}。`
            : `任务编号 C-${taskId}，当前状态：${started.status}。`;
        return { action: 'submit', replyText, taskId, result: started };
      }

      const rows = readOwnerTasks(store, verified.route, verified.ownerSenderId);
      const requestedId = intent.taskId ?? extractQueryId(text(inbound.text));
      let candidates = requestedId ? rows.filter(row => row.taskId.toLowerCase() === requestedId) : rows;
      if (requestedId && candidates.length === 0) return { action: 'query', replyText: `当前主人私聊里没有编号 C-${requestedId} 的本机 Codex 任务。`, taskId: null };
      if (!requestedId) {
        const active = candidates.filter(row => ['pending', 'claimed'].includes(row.status));
        if (active.length === 1) candidates = active;
        else if (active.length > 1) candidates = active;
        else if (candidates.length > 1) candidates = candidates;
      }
      if (!requestedId && candidates.length > 1) {
        const ids = candidates.slice(0, 5).map(row => `C-${row.taskId}`).join('、');
        return { action: 'query', replyText: `找到多条本机 Codex 任务（${ids}${candidates.length > 5 ? ' 等' : ''}），请带编号查询。`, taskId: null, ambiguous: true };
      }
      if (!candidates.length) return { action: 'query', replyText: '这条主人私聊还没有本机 Codex 任务。', taskId: null };
      const record = candidates[0];
      let execution = null;
      if (readExecution) {
        try {
          const observed = await readExecution(record.taskId);
          const observedSource = observed?.source ?? observed;
          if (observed && observed.taskId === record.taskId
              && observedSource.sourceSenderId === verified.ownerSenderId
              && observedSource.sourceMessageId === record.input.sourceMessageId
              && observed.sessionId === routeParts(verified.route).sessionId
              && idValue(observed.botId) === routeParts(verified.route).botId) execution = observed;
        } catch { execution = null; }
      }
      return { action: 'query', replyText: summarizeRecord(record, execution), taskId: record.taskId, status: record.status };
    },
  });
}

