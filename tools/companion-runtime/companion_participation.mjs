// Deterministic participation and bounded-context helpers for the SnowLuma
// companion path. This module has no transport, filesystem, or Codex-session
// side effects.

const MODES = new Set(['quiet', 'natural', 'active']);
const SECRET_PATTERNS = [
  /-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----/i,
  /\bBearer\s+[A-Za-z0-9._~+/-]+=*/i,
  /\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b/i,
  /\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|passwd|secret)\s*[:=]\s*[^\s,;]+/i,
];

function id(value) {
  if (value === undefined || value === null) return null;
  const text = String(value).trim();
  return text.length ? text : null;
}

function eventText(event) {
  return typeof event?.raw_message === 'string' ? event.raw_message
    : typeof event?.text === 'string' ? event.text : '';
}

function stripCq(text) {
  return text.replace(/\[CQ:[^\]]*\]/g, '');
}

function hasBotMention(event, botId, text) {
  if (event?.atBot === true || event?.to_me === true || event?.mentionsBot === true) return true;
  if (botId && Array.isArray(event?.mentions) && event.mentions.some(value => id(value) === botId)) return true;
  if (botId && new RegExp(`\\[CQ:at,[^\\]]*qq=${botId}(?:,|\\])`).test(text)) return true;
  return false;
}

function quotesBot(event, botId, session, text) {
  if (event?.replyToBot === true || event?.quotedBot === true) return true;
  const senderIds = [
    event?.reply?.sender?.user_id, event?.reply?.sender_id,
    event?.quotedMessage?.sender?.user_id, event?.quotedMessage?.user_id,
    event?.quotedSenderId, event?.replySenderId,
  ].map(id);
  if (botId && senderIds.includes(botId)) return true;
  const knownIds = new Set((session?.botMessageIds ?? []).map(id).filter(Boolean));
  if (!knownIds.size) return false;
  const match = text.match(/\[CQ:reply,[^\]]*\bid=(-?\d+)/);
  return !!match && knownIds.has(match[1]);
}

function mentionsConfiguredName(text, names) {
  const plain = stripCq(text).toLocaleLowerCase();
  return (Array.isArray(names) ? names : []).some(name => {
    const value = typeof name === 'string' ? name.trim().toLocaleLowerCase() : '';
    return value.length > 0 && plain.includes(value);
  });
}

function normalizeState(state = {}) {
  return {
    seenMessageKeys: Array.isArray(state.seenMessageKeys) ? state.seenMessageKeys : [],
    lastResponseAtBySession: state.lastResponseAtBySession && typeof state.lastResponseAtBySession === 'object'
      ? state.lastResponseAtBySession : {},
    sendOutcomes: state.sendOutcomes && typeof state.sendOutcomes === 'object' ? state.sendOutcomes : {},
  };
}

function messageKey(sessionId, messageId) {
  return `${sessionId}\0${String(messageId)}`;
}

/**
 * Decide whether one inbound event may enter the companion's reply pipeline.
 *
 * `session` must contain a stable `sessionId`, `targetType` (`private` or
 * `group`), and `targetId`. Optional session fields: `enabled`, `paused`,
 * `mode`, `currentTopicId`, and known `botMessageIds`.
 * `config` may contain `botId`, `privateUserId`, `names`, and `cooldownMs`.
 * The event may be a OneBot event or the normalized fields described above.
 */
export function decideParticipation({ event, session, config = {}, state, now = Date.now() } = {}) {
  const s = normalizeState(state);
  if (!session || typeof session.sessionId !== 'string' || !session.sessionId
      || !['private', 'group'].includes(session.targetType) || !id(session.targetId)) {
    return { action: 'ignore', reason: 'session_invalid' };
  }
  if (session.enabled === false || session.paused === true || config.enabled === false || config.paused === true) {
    return { action: 'ignore', reason: 'disabled_or_paused', sessionId: session.sessionId };
  }
  if (!event || !Number.isSafeInteger(event.message_id) || event.message_id === 0) {
    return { action: 'ignore', reason: 'message_id_invalid', sessionId: session.sessionId };
  }
  const botId = id(config.botId ?? event.self_id);
  if (config.botId !== undefined && event.self_id !== undefined && id(config.botId) !== id(event.self_id)) {
    return { action: 'ignore', reason: 'bot_identity_mismatch', sessionId: session.sessionId, messageId: event.message_id };
  }
  const senderId = id(event.user_id ?? event.sender?.user_id);
  const embeddedSenderId = id(event.sender?.user_id);
  if (!senderId || (botId && (senderId === botId || embeddedSenderId === botId))
      || embeddedSenderId && embeddedSenderId !== senderId || event.self === true || event.is_self === true) {
    return { action: 'ignore', reason: 'self_or_sender_invalid', sessionId: session.sessionId, messageId: event.message_id };
  }
  if (event.sessionId !== undefined && event.sessionId !== session.sessionId) {
    return { action: 'ignore', reason: 'session_mismatch', sessionId: session.sessionId, messageId: event.message_id };
  }

  const text = eventText(event);
  const messageType = event.message_type ?? (session.targetType === 'private' ? 'private' : 'group');
  let targetId;
  if (session.targetType === 'private' && messageType === 'private') targetId = id(event.user_id ?? event.sender?.user_id);
  else if (session.targetType === 'group' && messageType === 'group') targetId = id(event.group_id);
  else return { action: 'ignore', reason: 'target_type_mismatch', sessionId: session.sessionId, messageId: event.message_id };
  if (targetId !== id(session.targetId)) {
    return { action: 'ignore', reason: 'cross_target', sessionId: session.sessionId, messageId: event.message_id };
  }

  const key = messageKey(session.sessionId, event.message_id);
  if (s.seenMessageKeys.includes(key)) {
    return { action: 'ignore', reason: 'duplicate', sessionId: session.sessionId, messageId: event.message_id, key };
  }

  let trigger;
  // A private worker is bound to one fixed user and is evaluated before any
  // group participation policy. Group mode never disables that fixed route.
  if (session.targetType === 'private') {
    const fixedUser = id(config.privateUserId ?? session.targetId);
    if (senderId !== fixedUser) return { action: 'ignore', reason: 'private_sender_mismatch', sessionId: session.sessionId, messageId: event.message_id, key };
    trigger = 'private_fixed_target';
  } else {
    const mode = session.mode ?? config.mode ?? 'quiet';
    if (!MODES.has(mode)) return { action: 'ignore', reason: 'mode_invalid', sessionId: session.sessionId, messageId: event.message_id, key };
    if (mode === 'quiet') return { action: 'ignore', reason: 'group_quiet', sessionId: session.sessionId, messageId: event.message_id, key };
    if (hasBotMention(event, botId, text)) trigger = 'direct_mention';
    else if (quotesBot(event, botId, session, text)) trigger = 'reply_to_bot';
    else if (mentionsConfiguredName(text, config.names)) trigger = 'configured_name';
    else if (mode === 'active' && session.currentTopicId
      && (event.topicReply === true || id(event.replyToTopicId) === id(session.currentTopicId))) trigger = 'explicit_topic_reply';
    else trigger = 'natural_candidate';
  }

  const cooldownMs = Number.isFinite(config.cooldownMs) && config.cooldownMs > 0 ? config.cooldownMs : 0;
  const lastAt = s.lastResponseAtBySession[session.sessionId];
  // Natural candidates are throttled by the worker at actual model start, so
  // model silence and cross-batch attempts count as well as accepted replies.
  if (trigger !== 'natural_candidate' && cooldownMs && Number.isFinite(lastAt) && now - lastAt < cooldownMs) {
    return { action: 'ignore', reason: 'cooldown', sessionId: session.sessionId, messageId: event.message_id, key, trigger };
  }
  return { action: 'reply', reason: 'eligible', sessionId: session.sessionId, targetType: session.targetType,
    targetId: id(session.targetId), senderId, messageId: event.message_id, key, trigger, text };
}

/** Persist a routing decision in an immutable in-memory state projection. */
export function rememberIncoming(state, decision) {
  const s = normalizeState(state);
  if (!decision?.key || !decision.sessionId) return s;
  if (s.seenMessageKeys.includes(decision.key)) return s;
  return { ...s, seenMessageKeys: [...s.seenMessageKeys, decision.key] };
}

/** Record an actual accepted or uncertain reply result for cooldown purposes. */
export function recordResponse(state, { sessionId, at = Date.now(), status } = {}) {
  const s = normalizeState(state);
  if (!sessionId || !['accepted', 'unknown'].includes(status) || !Number.isFinite(at)) return s;
  return { ...s, lastResponseAtBySession: { ...s.lastResponseAtBySession, [sessionId]: at } };
}

/** Mark a send attempt before calling the sender. Unknown/accepted are terminal. */
export function beginSend(state, key) {
  const s = normalizeState(state);
  if (typeof key !== 'string' || !key) return { state: s, allowed: false, reason: 'key_invalid' };
  const prior = s.sendOutcomes[key];
  if (prior === 'accepted' || prior === 'unknown' || prior === 'attempting') {
    return { state: s, allowed: false, reason: prior };
  }
  return { state: { ...s, sendOutcomes: { ...s.sendOutcomes, [key]: 'attempting' } }, allowed: true, reason: 'first_attempt' };
}

/** Record sender evidence. A later call cannot reopen accepted/unknown sends. */
export function finishSend(state, key, status) {
  const s = normalizeState(state);
  if (typeof key !== 'string' || !key || !['accepted', 'unknown', 'rejected'].includes(status)) return s;
  const prior = s.sendOutcomes[key];
  if (prior === 'accepted' || prior === 'unknown') return s;
  if (prior !== 'attempting') return s;
  return { ...s, sendOutcomes: { ...s.sendOutcomes, [key]: status } };
}

function isSecretText(content) {
  return SECRET_PATTERNS.some(pattern => pattern.test(content));
}

function charCount(text) {
  return Array.from(text).length;
}

/**
 * Build a recent context suffix under both message and Unicode-code-point
 * budgets. Messages are whole; an over-budget/current sensitive message makes
 * the build unavailable instead of silently truncating it.
 */
export function buildBoundedContext({ history = [], currentMessage, maxMessages = 8, maxChars = 12000,
  preserveProvenance = false } = {}) {
  if (!currentMessage || typeof currentMessage.content !== 'string'
      || !['user', 'assistant'].includes(currentMessage.role)) {
    return { status: 'unavailable', reason: 'current_message_invalid', messages: [] };
  }
  if (!Number.isSafeInteger(maxMessages) || maxMessages < 1 || !Number.isSafeInteger(maxChars) || maxChars < 1) {
    return { status: 'unavailable', reason: 'budget_invalid', messages: [] };
  }
  const provenance = row => {
    if (preserveProvenance !== true) return {};
    const result = {};
    for (const key of ['id','sourceId','senderId','createdAt','timestamp','mediaFile']) {
      const value = row?.[key];
      if (typeof value === 'string' && value.length > 0 && value.length <= 500 && !/[\u0000-\u001f]/.test(value)) result[key] = value;
    }
    return result;
  };
  const current = { role: currentMessage.role, content: currentMessage.content, ...provenance(currentMessage) };
  if (currentMessage.sensitive === true || currentMessage.containsSecret === true || isSecretText(current.content)) {
    return { status: 'unavailable', reason: 'current_message_sensitive', messages: [] };
  }
  const currentChars = charCount(current.content);
  if (currentChars > maxChars) return { status: 'unavailable', reason: 'current_message_over_budget', messages: [] };
  const selected = [current];
  let usedChars = currentChars;
  const candidates = Array.isArray(history) ? history : [];
  for (let index = candidates.length - 1; index >= 0 && selected.length < maxMessages; index--) {
    const item = candidates[index];
    if (!item || !['user', 'assistant'].includes(item.role) || typeof item.content !== 'string'
        || item.id !== undefined && currentMessage.id !== undefined && String(item.id) === String(currentMessage.id)) { continue; }
    if (item.sensitive === true || item.containsSecret === true || isSecretText(item.content)) { continue; }
    const size = charCount(item.content);
    if (usedChars + size > maxChars) break;
    selected.unshift({ role: item.role, content: item.content, ...provenance(item) });
    usedChars += size;
  }
  return { status: 'ok', messages: selected, messageCount: selected.length, charCount: usedChars,
    omittedHistoryMessages: candidates.length - (selected.length - 1) };
}

/**
 * Close a listener batch only after every listed message was processed and
 * every corresponding send was accepted. Unknown and unprocessed entries keep
 * the batch open. The caller must ACK only the returned `acknowledge: true`.
 */
export function evaluateBatchClose({ batch, processedMessageIds = [], deliveries = [], silences = [] } = {}) {
  if (!batch || !Array.isArray(batch.messageIds) || batch.messageIds.length === 0
      || !batch.batchId || !batch.sessionId) {
    return { acknowledge: false, reason: 'batch_invalid' };
  }
  const ids = batch.messageIds.map(value => String(value));
  if (new Set(ids).size !== ids.length) return { acknowledge: false, reason: 'batch_duplicate_ids' };
  const processed = new Set(processedMessageIds.map(String));
  const missingProcessed = ids.filter(value => !processed.has(value));
  if (missingProcessed.length) return { acknowledge: false, reason: 'messages_unprocessed', missingMessageIds: missingProcessed };
  const scopedDeliveries = deliveries.filter(item => item && item.sessionId === batch.sessionId);
  const deliveryIds = scopedDeliveries.map(item => String(item.messageId));
  if (new Set(deliveryIds).size !== deliveryIds.length) return { acknowledge: false, reason: 'delivery_duplicate_ids' };
  const byId = new Map(scopedDeliveries.map(item => [String(item.messageId), item.status]));
  const scopedSilences = silences.filter(item => item && item.sessionId === batch.sessionId);
  const silentIds = scopedSilences.map(item => String(item.messageId));
  if (new Set(silentIds).size !== silentIds.length || silentIds.some(value => byId.has(value))) {
    return { acknowledge: false, reason: 'outcome_conflict' };
  }
  if (scopedSilences.some(item => item.status !== 'silent' || typeof item.reason !== 'string' || !item.reason.trim())) {
    return { acknowledge: false, reason: 'silence_invalid' };
  }
  const silent = new Set(silentIds);
  const unknown = ids.filter(value => byId.get(value) === 'unknown');
  if (unknown.length) return { acknowledge: false, reason: 'delivery_unknown', unknownMessageIds: unknown };
  const notAccepted = ids.filter(value => byId.get(value) !== 'accepted' && !silent.has(value));
  if (notAccepted.length) return { acknowledge: false, reason: 'messages_not_delivered', messageIds: notAccepted };
  return { acknowledge: true, reason: silentIds.length ? 'batch_fully_handled' : 'batch_fully_delivered', batchId: batch.batchId,
    sessionId: batch.sessionId, messageIds: ids };
}

export function createParticipationState() {
  return { seenMessageKeys: [], lastResponseAtBySession: {}, sendOutcomes: {} };
}
