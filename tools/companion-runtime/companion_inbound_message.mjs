import { createHash } from 'node:crypto';

export const MAX_SEGMENTS = 64;
export const MAX_OWN_TEXT = 1200;

const CQ_RE = /\[CQ:([a-zA-Z0-9_-]+)(?:,([^\]]*))?\]/g;
const TYPE_FIELDS = {
  text: ['text'], at: ['qq', 'name'], face: ['id'], mface: ['id', 'emoji_id', 'emoji_package_id', 'key', 'file', 'file_id', 'url', 'summary'],
  image: ['file', 'file_id', 'id', 'url', 'type', 'sub_type', 'summary', 'name', 'emoji_id', 'emoji_package_id', 'key'],
  record: ['file', 'file_id', 'file_hash', 'hash', 'uuid', 'id', 'url', 'magic', 'magic_id', 'type', 'name'],
  video: ['file', 'file_id', 'id', 'url', 'cover', 'thumbnail', 'name', 'size'],
  file: ['file', 'file_id', 'file_hash', 'hash', 'uuid', 'id', 'url', 'name', 'size', 'busid', 'type'],
  forward: ['id', 'file_id', 'forward_id', 'res_id'], reply: ['id', 'message_id'],
  markdown: ['content', 'text', 'title'], json: ['data', 'content', 'prompt', 'title'],
  node: ['name', 'uin', 'content', 'time', 'user_id', 'message_id'],
  dice: ['result'], rps: ['result'], shake: [], poke: ['type', 'id', 'name'],
  share: ['url', 'title', 'content', 'image'], contact: ['type', 'id'], location: ['lat', 'lon', 'title', 'content'],
};
const asString = value => typeof value === 'string' ? value : (typeof value === 'number' && Number.isFinite(value) ? String(value) : '');
const sha256 = value => createHash('sha256').update(value).digest('hex');
const truncateChars = (value, max) => Array.from(value).slice(0, max).join('');

function escapeDecode(value) {
  return String(value).replace(/&#91;/gi, '[').replace(/&#93;/gi, ']').replace(/&#44;/gi, ',').replace(/&amp;/gi, '&');
}

function stableUrl(value) {
  if (typeof value !== 'string') return value;
  try {
    const parsed = new URL(value);
    parsed.search = '';
    parsed.hash = '';
    return parsed.toString();
  } catch {
    return value.split(/[?#]/, 1)[0];
  }
}

function boundedValue(value, depth = 0) {
  if (depth > 3) return '[深层内容已省略]';
  if (value === null || typeof value === 'boolean' || typeof value === 'number') return value;
  if (typeof value === 'string') return value.slice(0, 2048);
  if (Array.isArray(value)) return value.slice(0, 16).map(item => boundedValue(item, depth + 1));
  if (value && typeof value === 'object') {
    const out = Object.create(null);
    for (const key of Object.keys(value).sort().slice(0, 24)) {
      if (key.length <= 64) out[key] = boundedValue(value[key], depth + 1);
    }
    return out;
  }
  return '';
}

function fieldsFor(type, data) {
  const known = TYPE_FIELDS[type];
  if (!known) return boundedValue(data);
  const out = Object.create(null);
  if (data && typeof data === 'object' && !Array.isArray(data)) {
    for (const key of known) if (Object.hasOwn(data, key)) out[key] = boundedValue(data[key]);
  } else if (type === 'text' && typeof data === 'string') out.text = data.slice(0, 8192);
  return out;
}

function parseCQ(raw) {
  const result = [];
  let cursor = 0;
  CQ_RE.lastIndex = 0;
  for (const match of raw.matchAll(CQ_RE)) {
    if (match.index > cursor) result.push({ type: 'text', data: { text: escapeDecode(raw.slice(cursor, match.index)) } });
    const type = match[1].toLowerCase();
    const params = Object.create(null);
    for (const pair of (match[2] ?? '').split(',')) {
      const ix = pair.indexOf('=');
      if (ix < 1) continue;
      const key = pair.slice(0, ix).trim().toLowerCase();
      if (/^[a-z][a-z0-9_]{0,31}$/.test(key) && !Object.hasOwn(params, key)) params[key] = escapeDecode(pair.slice(ix + 1));
    }
    result.push({ type, data: fieldsFor(type, params) });
    cursor = match.index + match[0].length;
  }
  if (cursor < raw.length) result.push({ type: 'text', data: { text: escapeDecode(raw.slice(cursor)) } });
  return result.length ? result : [{ type: 'text', data: { text: raw } }];
}

function normalizeSegments(event) {
  if (Array.isArray(event.message)) {
    return event.message.slice(0, MAX_SEGMENTS).map(segment => {
      const type = typeof segment?.type === 'string' && /^[a-zA-Z0-9_-]{1,64}$/.test(segment.type)
        ? segment.type.toLowerCase() : 'unknown';
      return { type, data: fieldsFor(type, segment?.data) };
    });
  }
  if (typeof event.raw_message === 'string') return parseCQ(event.raw_message).slice(0, MAX_SEGMENTS);
  return [];
}

function ownTextFrom(segments) {
  return truncateChars(segments.filter(segment => segment.type === 'text')
    .map(segment => asString(segment.data?.text)).join(''), MAX_OWN_TEXT);
}

function scopeIsValid(scope) {
  return !!scope && typeof scope === 'object'
    && typeof scope.sessionId === 'string' && scope.sessionId.length > 0 && scope.sessionId.length <= 256
    && (scope.kind === 'group' || scope.kind === 'private')
    && (typeof scope.conversationId === 'string' || Number.isSafeInteger(scope.conversationId))
    && String(scope.conversationId).length > 0 && String(scope.conversationId).length <= 128
    && (typeof scope.botId === 'string' || Number.isSafeInteger(scope.botId))
    && String(scope.botId).length > 0 && String(scope.botId).length <= 128;
}

function eventScopeMatches(event, scope, sourceKind) {
  if (sourceKind === 'group_upload') {
    return event.self_id !== undefined && String(event.self_id) === String(scope.botId)
      && String(event.group_id ?? '') === String(scope.conversationId);
  }
  if (event.self_id === undefined || String(event.self_id) !== String(scope.botId)) return false;
  const messageType = event.message_type ?? (scope.kind === 'group' ? 'group' : 'private');
  if (messageType !== scope.kind) return false;
  if (scope.kind === 'group') return String(event.group_id ?? '') === String(scope.conversationId);
  const peer = event.user_id ?? event.sender?.user_id;
  return String(peer ?? '') === String(scope.conversationId)
    && (event.user_id === undefined || event.sender?.user_id === undefined || String(event.user_id) === String(event.sender.user_id))
    && (event.group_id === undefined || event.group_id === null);
}

function stableSegment(segment) {
  const data = { ...segment.data };
  for (const key of ['url', 'cover', 'image']) if (typeof data[key] === 'string') data[key] = stableUrl(data[key]);
  return { type: segment.type, data };
}

function envelopeHash(scope, messageId, senderId, sourceKind, segments, ownText) {
  const stable = segments.map(stableSegment);
  const stableScope = { sessionId: scope.sessionId, kind: scope.kind, conversationId: scope.conversationId, botId: scope.botId };
  return sha256(JSON.stringify({ schema: 'companion-inbound-v1', scope: stableScope, messageId, senderId, sourceKind, ownText, segments: stable }));
}

function syntheticMessageId(scope, event, segments) {
  const stableScope = { sessionId: scope.sessionId, kind: scope.kind, conversationId: scope.conversationId, botId: scope.botId };
  const stable = { scope: stableScope, post_type: event.post_type, notice_type: event.notice_type, group_id: event.group_id,
    user_id: event.user_id, operator_id: event.operator_id, time: event.time ?? null,
    segments: segments.map(stableSegment) };
  // 53-bit positive digest projection is stable across duplicate delivery and URL signature rotation.
  const number = Number(BigInt(`0x${sha256(JSON.stringify(stable)).slice(0, 13)}`) & ((1n << 53n) - 1n));
  return number || 1;
}

function groupUploadSegments(event) {
  const file = event.file && typeof event.file === 'object' ? event.file : {};
  return [{ type: 'file', data: fieldsFor('file', file) }];
}

function makeEnvelope(event, scope, segments, messageId, sourceKind, senderId) {
  const ownText = ownTextFrom(segments);
  return { schema: 'companion-inbound-v1', scope: { sessionId: scope.sessionId, kind: scope.kind,
    conversationId: scope.conversationId, botId: scope.botId }, messageId, senderId,
    ownText, segments, contentHash: envelopeHash(scope, messageId, senderId, sourceKind, segments, ownText), status: 'ok',
    ...(Number.isSafeInteger(event.time) && event.time > 0 ? { sourceOccurredAt: event.time } : {}),
    source_kind: sourceKind };
}

export function normalizeInbound(event, scope, options = {}) {
  if (!event || typeof event !== 'object' || !scopeIsValid(scope)) {
    return { schema: 'companion-inbound-v1', scope: scope ?? null, messageId: 0, senderId: '', ownText: '',
      segments: [], contentHash: sha256('invalid-scope'), status: 'refused', code: 'invalid_scope_or_event' };
  }
  const isUpload = event.post_type === 'notice' && event.notice_type === 'group_upload';
  const sourceKind = isUpload ? 'group_upload' : 'message';
  if (isUpload ? scope.kind !== 'group' : event.post_type !== 'message') {
    return { schema: 'companion-inbound-v1', scope, messageId: 0, senderId: '', ownText: '', segments: [],
      contentHash: sha256('unsupported-event'), status: 'refused', code: 'unsupported_event' };
  }
  if (!eventScopeMatches(event, scope, sourceKind)) {
    return { schema: 'companion-inbound-v1', scope, messageId: 0, senderId: '', ownText: '', segments: [],
      contentHash: sha256('scope-mismatch'), status: 'refused', code: 'scope_mismatch' };
  }
  if (isUpload && (!event.file || typeof event.file !== 'object' || Array.isArray(event.file) || !Object.keys(event.file).length)) {
    return { schema: 'companion-inbound-v1', scope, messageId: 0, senderId: asString(event.user_id ?? event.operator_id), ownText: '', segments: [],
      contentHash: sha256('missing-upload-file'), status: 'refused', code: 'missing_file_metadata' };
  }
  const segments = isUpload ? groupUploadSegments(event) : normalizeSegments(event);
  if (!segments.length) {
    return { schema: 'companion-inbound-v1', scope, messageId: 0, senderId: '', ownText: '', segments: [],
      contentHash: sha256('missing-content'), status: 'refused', code: 'missing_message_content' };
  }
  if (!Array.isArray(event.message) && !isUpload && typeof event.raw_message !== 'string') {
    return { schema: 'companion-inbound-v1', scope, messageId: 0, senderId: '', ownText: '', segments: [],
      contentHash: sha256('missing-content'), status: 'refused', code: 'missing_message_content' };
  }
  const sender = asString(event.user_id ?? event.sender?.user_id ?? event.operator_id);
  const id = Number(event.message_id);
  const hasNativeId = Number.isSafeInteger(id) && id !== 0;
  const messageId = hasNativeId ? id : (isUpload ? syntheticMessageId(scope, event, segments) : 0);
  if (!Number.isSafeInteger(messageId) || messageId === 0) {
    return { schema: 'companion-inbound-v1', scope, messageId: 0, senderId: sender, ownText: '', segments: [],
      contentHash: sha256('invalid-message-id'), status: 'refused', code: 'invalid_message_id' };
  }
  const envelope = makeEnvelope(event, scope, segments, messageId, isUpload && !hasNativeId ? 'group_upload_synthetic' : sourceKind, sender);
  if (segments.length >= MAX_SEGMENTS && ((event.message?.length ?? 0) > MAX_SEGMENTS || !event.message && (event.raw_message?.match(CQ_RE)?.length ?? 0) + 1 > MAX_SEGMENTS)) {
    envelope.code = 'segments_truncated';
  }
  if (options.maxOwnText !== undefined && Number.isInteger(options.maxOwnText) && options.maxOwnText >= 0 && Array.from(envelope.ownText).length > options.maxOwnText) {
    envelope.ownText = truncateChars(envelope.ownText, options.maxOwnText);
    envelope.contentHash = envelopeHash(scope, messageId, sender, envelope.source_kind, segments, envelope.ownText);
    envelope.code = 'own_text_truncated';
  }
  return envelope;
}

function segmentSummary(segment) {
  const d = segment.data ?? {};
  if (segment.type === 'text') return asString(d.text);
  if (segment.type === 'reply') return '[引用消息：由同scope读取器解析]';
  if (segment.type === 'forward') return '[转发消息：由同scope读取器解析]';
  if (segment.type === 'image') return '[图片]';
  if (segment.type === 'record') return '[语音]';
  if (segment.type === 'video') return '[视频]';
  if (segment.type === 'file') return `[文件${d.name ? ` ${asString(d.name).slice(0, 100)}` : ''}]`;
  if (segment.type === 'at') return `@${asString(d.name || d.qq || '用户').slice(0, 80)}`;
  if (segment.type === 'face' || segment.type === 'mface') return '[表情]';
  if (segment.type === 'markdown') return `[Markdown] ${asString(d.content ?? d.text).slice(0, 240)}`;
  if (segment.type === 'json') return '[JSON卡片：内容尚未安全解析]';
  return `[未知类型:${segment.type}]`;
}

export function renderInboundText(envelope, { maxChars = 1200 } = {}) {
  const cap = Number.isInteger(maxChars) ? Math.max(0, Math.min(maxChars, 12000)) : 1200;
  if (!envelope || envelope.schema !== 'companion-inbound-v1') return '[输入内容无效]'.slice(0, cap);
  if (envelope.status !== 'ok') return `[输入未能规范化：${asString(envelope.code || 'unknown_error')}]`.slice(0, cap);
  const summaries = (Array.isArray(envelope.segments) ? envelope.segments : []).map(segmentSummary);
  let text = summaries.join('');
  if (envelope.code === 'segments_truncated') text += ' [后续片段已截断]';
  if (Array.from(text).length > cap) text = `${truncateChars(text, Math.max(0, cap - 1))}…`;
  return text;
}

export function asInboundMessageEvent(event, scope) {
  if (!event || typeof event !== 'object' || !scopeIsValid(scope)) return null;
  const envelope = normalizeInbound(event, scope);
  if (envelope.status !== 'ok') return null;
  return { ...event, post_type: 'message', message_type: scope.kind, message_id: envelope.messageId,
    self_id: event.self_id ?? scope.botId, ...(scope.kind === 'group' ? { group_id: scope.conversationId } : { user_id: envelope.senderId || scope.conversationId }),
    raw_message: envelope.ownText, message: envelope.segments, source_kind: envelope.source_kind,
    inbound_envelope: envelope };
}
