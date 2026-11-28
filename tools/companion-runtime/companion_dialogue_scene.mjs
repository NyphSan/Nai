const DEFAULT_SUPPLEMENTAL_BUDGET = 6000;

const object = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const text = value => typeof value === 'string' ? value : '';

function scopeToken(value) {
  if (!object(value)) return null;
  const channel = value.channel ?? value.kind ?? value.conversation_kind;
  const session = value.session_id ?? value.sessionId;
  const conversation = value.group_id ?? value.groupId ?? value.peer_id ?? value.peerId
    ?? value.conversation_id ?? value.conversationId;
  const bot = value.bot_id ?? value.botId;
  if (![channel, session, conversation, bot].some(item => item !== undefined && item !== null)) return null;
  return [channel, session, conversation, bot];
}

function observationScope(learning) {
  return scopeToken(learning.scope) ?? scopeToken(learning);
}

function explicitScopeMismatch(scene, learning) {
  const sceneScope = scopeToken(scene);
  const learningScope = observationScope(learning);
  return sceneScope !== null && learningScope !== null && sceneScope.some((field, index) =>
    field != null && learningScope[index] != null && String(field) !== String(learningScope[index]));
}

function sourceId(value) {
  for (const key of ['source_id', 'sourceId', 'sourceKey', 'source_key', 'id', 'message_id', 'messageId']) {
    const candidate = value?.[key];
    if (typeof candidate === 'string' && candidate.length > 0) return candidate;
    if (typeof candidate === 'number' && Number.isFinite(candidate)) return String(candidate);
  }
  return null;
}

function sourceIds(value) {
  const ids = [];
  for (const key of ['source_id', 'sourceId', 'sourceKey', 'source_key', 'id', 'message_id', 'messageId']) {
    const candidate = value?.[key];
    if (typeof candidate === 'string' && candidate.length > 0) ids.push(candidate);
    else if (typeof candidate === 'number' && Number.isFinite(candidate)) ids.push(String(candidate));
  }
  return ids;
}

function speakerId(value) {
  for (const key of ['sender_id', 'senderId', 'user_id', 'userId', 'actor_id', 'actorId', 'speaker_id', 'speakerId']) {
    const candidate = value?.[key];
    if (typeof candidate === 'string' && candidate.length > 0) return candidate;
    if (typeof candidate === 'number' && Number.isFinite(candidate)) return String(candidate);
  }
  return null;
}

export function isDialogueToolEvent(row) {
  return row?.role === 'user' && /^(?:task-result|task-preview-experience):/
    .test(String(row.sourceId ?? row.source_id ?? ''));
}

function syntheticMessage(message) {
  if (!object(message) || message.role !== 'user') return true;
  if (message.event === 'task_result' || message.event === 'heartbeat' || message.event === 'mood_wake' || message.event === 'task_result_reply'
      || message.event === 'task_preview_experience') return true;
  if (/^(?:task-result|task_result|task-result-reply|media-event|tool-event):/i.test(String(message.id ?? message.sourceId ?? ''))) return true;
  if (typeof message.content === 'string') {
    try {
      const parsed = JSON.parse(message.content);
      if (object(parsed) && ['task_result', 'heartbeat', 'mood_wake', 'task_result_reply', 'task_preview_experience'].includes(parsed.event)) return true;
    } catch {}
  }
  return false;
}

function humanMessages(scene) {
  return Array.isArray(scene.messages) ? scene.messages.filter(message => !syntheticMessage(message)) : [];
}

function dedupeObservations(scene, learning) {
  if (!Array.isArray(learning.observations)) return learning.observations;
  const mismatch = explicitScopeMismatch(scene, learning);
  const messages = humanMessages(scene);
  const ids = new Set(messages.flatMap(sourceIds));
  const exactTextsBySpeaker = new Set();
  if (!mismatch) {
    for (const message of messages) {
      const speaker = speakerId(message);
      const content = text(message.content);
      if (sourceIds(message).length === 0 && speaker !== null && content.length > 0) {
        exactTextsBySpeaker.add(JSON.stringify([speaker, content]));
      }
    }
  }
  const seenIds = new Set();
  return learning.observations.flatMap(observation => {
    if (!object(observation)) return [observation];
    const id = sourceId(observation);
    if (id !== null) {
      if (seenIds.has(id)) return [];
      seenIds.add(id);
    }
    if (!mismatch && id !== null && ids.has(id)) {
      // Keep the source handle used by qq_memory while avoiding a second copy of its quote.
      return [{source_id:id, ...(speakerId(observation) !== null ? {sender_id:speakerId(observation)} : {}),
        repeated_in_recent_message:true}];
    }
    const speaker = speakerId(observation);
    const observedText = text(observation.text ?? observation.excerpt);
    if (!mismatch && id === null && speaker !== null && observedText.length > 0
        && exactTextsBySpeaker.has(JSON.stringify([speaker, observedText]))) return [];
    return [observation];
  });
}

function compactLearning(scene, budget) {
  const learning = scene.learning;
  if (!object(learning)) return learning;
  const observations = dedupeObservations(scene, learning);
  let base = Object.fromEntries(Object.entries(learning).filter(([key]) =>
    !['observations', 'entries', 'experiences', 'experience_index', 'relationship_context'].includes(key)));
  if (JSON.stringify(base).length > budget) {
    base = Object.fromEntries(['status', 'code'].filter(key => learning[key] !== undefined).map(key => [key, learning[key]]));
    for (const key of ['scope', 'scope_key', 'channel', 'kind', 'session_id', 'conversation_id', 'group_id', 'peer_id', 'bot_id']) {
      if (learning[key] === undefined) continue;
      base[key] = learning[key];
      if (JSON.stringify(base).length > budget) delete base[key];
    }
    if (JSON.stringify(base).length > budget) base = {};
  }
  const result = {...base};
  const size = () => JSON.stringify(result).length;
  const appendItem = (key, item) => {
    if (!Array.isArray(result[key])) result[key] = [];
    result[key].push(item);
    if (size() > budget) {
      result[key].pop();
      if (result[key].length === 0) delete result[key];
      return false;
    }
    return true;
  };

  // Keep source observations first: qq_memory authorization refers to these IDs.
  if (learning.relationship_context !== undefined) {
    result.relationship_context = learning.relationship_context;
    if (size() > budget) delete result.relationship_context;
  }
  for (const [key, value] of [['observations', observations], ['entries', learning.entries],
    ['experiences', learning.experiences]]) {
    if (!Array.isArray(value)) continue;
    for (const item of value) {
      if (!appendItem(key, item)) break;
    }
  }
  if (learning.experience_index !== undefined) {
    result.experience_index = learning.experience_index;
    if (size() > budget) delete result.experience_index;
  }
  return result;
}

/**
 * Project only supplemental learning context for the model-facing qq_get_prompt result.
 * Recent messages, quotes, media/task events, and tool authorization are retained as-is.
 */
export function projectDialogueScene(scene, {supplementalBudget = DEFAULT_SUPPLEMENTAL_BUDGET} = {}) {
  if (!object(scene)) return scene;
  if (!Number.isInteger(supplementalBudget) || supplementalBudget < 0) throw new TypeError('supplemental_budget_invalid');
  if (object(scene.scene)) {
    const projected = {...scene, scene: projectDialogueScene(scene.scene, {supplementalBudget})};
    return projected;
  }
  const projected = {...scene};
  if (object(scene.learning)) {
    projected.learning = explicitScopeMismatch(scene, scene.learning)
      ? {status:'unavailable',code:'scope_mismatch'}
      : compactLearning(scene, supplementalBudget);
  }
  if (!Array.isArray(scene.messages)) return projected;
  const internalRows = scene.messages.filter(isDialogueToolEvent);
  if (internalRows.length) {
    const internal = new Set(internalRows);
    projected.messages = scene.messages.filter(row => !internal.has(row));
    projected.tool_events = internalRows.slice(-2).map(row => ({
      source_id: row.sourceId ?? row.source_id, content: row.content,
    }));
  }
  return projected;
}

export const DIALOGUE_SCENE_SUPPLEMENTAL_BUDGET = DEFAULT_SUPPLEMENTAL_BUDGET;
