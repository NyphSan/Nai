#!/usr/bin/env node
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import {resolveSticker} from './companion_sticker.mjs';
import {isolatedQqProfile} from './companion_qq_isolation.mjs';

const SDK_URL = 'file:///C:/Users/LocalUser/Documents/Codex/2026-08-30/qq-ai-friend-discussion/work/qq-bridge/node_modules/@snowluma/sdk/dist/index.js';
const WS_URL = 'ws://127.0.0.1:3001/';
const MAX_TEXT_CHARS = 1200;
const MAX_LIST_SECONDS = 60;
const MAX_LIST_EVENTS = 3;
const MAX_CAPTURE_SECONDS = 3600;
const INBOX_NAME = 'first-private-input.json';
const LISTENER_READY_MARKER = 'QQ_PRIVATE_LISTENER_READY';
const EVENT_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const CQ_RE = /\[CQ:[^\]]*\]/g;

export class QqRuntimeError extends Error {}

export function readyMarkerForCommand(command, stderr = process.stderr) {
  return command === 'listen' || command === 'capture'
    ? (marker) => stderr.write(`${marker}\n`)
    : () => {};
}

function readConfig(root, sessionId) {
  const configPath = path.join(root, 'qq-private.json');
  try {
    if (fs.lstatSync(configPath).isSymbolicLink()) throw new QqRuntimeError('config unavailable');
    const config = JSON.parse(fs.readFileSync(configPath, 'utf8'));
    if (!config || typeof config !== 'object' || Array.isArray(config)) throw new QqRuntimeError('config invalid');
    if (typeof config.thread_id !== 'string' || !config.thread_id) throw new QqRuntimeError('config invalid');
    if (config.thread_id !== sessionId) return null;
    if (typeof config.enabled !== 'boolean'
      || !/^[1-9]\d*$/.test(config.bot_qq)
      || !/^[1-9]\d*$/.test(config.master_qq)
      || !Number.isSafeInteger(Number(config.bot_qq))
      || !Number.isSafeInteger(Number(config.master_qq))) {
      throw new QqRuntimeError('config invalid');
    }
    return config;
  } catch (error) {
    if (error instanceof QqRuntimeError) throw error;
    throw new QqRuntimeError('config unavailable');
  }
}

function resolveRoot(rootPath) {
  try {
    const root = fs.realpathSync(rootPath);
    if (!fs.statSync(root).isDirectory()) throw new Error('not a directory');
    return root;
  } catch {
    throw new QqRuntimeError('root unavailable');
  }
}

function withinRoot(root, candidate) {
  const relative = path.relative(root, candidate);
  return relative !== '' && relative !== '..' && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative);
}

function readTextFile(root, inputPath) {
  if (typeof inputPath !== 'string' || inputPath.split(/[\\/]/).includes('..')) {
    throw new QqRuntimeError('text path invalid');
  }
  const candidate = path.resolve(root, inputPath);
  if (!withinRoot(root, candidate) || path.relative(root, candidate).split(path.sep)[0] !== 'staging'
    || path.extname(candidate).toLowerCase() !== '.txt') {
    throw new QqRuntimeError('text path invalid');
  }
  let current = root;
  for (const component of path.relative(root, candidate).split(path.sep)) {
    current = path.join(current, component);
    try {
      if (fs.lstatSync(current).isSymbolicLink()) throw new QqRuntimeError('text path invalid');
    } catch (error) {
      if (error instanceof QqRuntimeError) throw error;
      if (current === candidate) throw new QqRuntimeError('text file unavailable');
    }
  }
  try {
    const stat = fs.statSync(candidate);
    if (!stat.isFile() || stat.size > 32 * 1024) throw new QqRuntimeError('text file invalid');
    const text = fs.readFileSync(candidate, 'utf8');
    if (!text.trim() || Array.from(text).length > MAX_TEXT_CHARS) throw new QqRuntimeError('text length invalid');
    return text;
  } catch (error) {
    if (error instanceof QqRuntimeError) throw error;
    throw new QqRuntimeError('text file unavailable');
  }
}

function readImageArtifact(root, inputPath, expectedHash, config) {
  if (typeof inputPath !== 'string' || inputPath.split(/[\\/]/).includes('..')
      || typeof expectedHash !== 'string' || !/^[a-f0-9]{64}$/i.test(expectedHash)) {
    throw new QqRuntimeError('artifact path invalid');
  }
  const candidate=path.resolve(root,inputPath);
  const relative=path.relative(root,candidate);
  const parts=relative.split(path.sep);
  if (!withinRoot(root,candidate) || parts.length!==4 || parts[0]!=='qq-worker-state'
      || parts[1]!=='image-artifacts' || !/^[A-Za-z0-9_-]{1,200}$/.test(parts[2])
      || !/^artifact\.(?:png|jpe?g)$/i.test(parts[3])) throw new QqRuntimeError('artifact path invalid');
  let current=root;
  try {
    for(const part of parts){current=path.join(current,part);const st=fs.lstatSync(current);if(st.isSymbolicLink())throw new QqRuntimeError('artifact path invalid');}
    const stat=fs.statSync(candidate);
    if(!stat.isFile()||stat.nlink!==1||stat.size<1||stat.size>25*1024*1024)throw new QqRuntimeError('artifact file invalid');
    const bytes=fs.readFileSync(candidate),hash=createHash('sha256').update(bytes).digest('hex');
    if(bytes.length!==stat.size||hash.toLowerCase()!==expectedHash.toLowerCase())throw new QqRuntimeError('artifact hash mismatch');
    const png=bytes.length>=8&&bytes.subarray(0,8).equals(Buffer.from([137,80,78,71,13,10,26,10]));
    const jpeg=bytes.length>=3&&bytes[0]===0xff&&bytes[1]===0xd8&&bytes[2]===0xff;
    if((parts[3].toLowerCase().endsWith('.png')&&!png)||(!parts[3].toLowerCase().endsWith('.png')&&!jpeg))throw new QqRuntimeError('artifact media invalid');
    const claimPath=path.join(path.dirname(candidate),'claim.json'),claimStat=fs.lstatSync(claimPath);
    if(claimStat.isSymbolicLink()||!claimStat.isFile()||claimStat.size>4096)throw new QqRuntimeError('artifact claim invalid');
    const claim=JSON.parse(fs.readFileSync(claimPath,'utf8'));
    const scopeHash=createHash('sha256').update(JSON.stringify({channel:'private',sessionId:config.thread_id,peerId:config.master_qq,botId:config.bot_qq})).digest('hex');
    if(claim.task_id!==parts[2]||claim.scope_hash!==scopeHash||typeof claim.claim_id!=='string')throw new QqRuntimeError('artifact scope mismatch');
    return {path:candidate,sha256:hash};
  } catch(error) {
    if(error instanceof QqRuntimeError)throw error;
    throw new QqRuntimeError('artifact unavailable');
  }
}

export function buildPrivateImagePayload({text,filePath},sdk) {
  if(!sdk||typeof sdk.chain!=='function'||typeof sdk.image!=='function')throw new QqRuntimeError('image payload unavailable');
  let message=sdk.chain();
  if(typeof text==='string'&&text.trim())message=message.text(text).br();
  return message.image(filePath);
}

function validateEventId(eventId) {
  if (typeof eventId !== 'string' || !EVENT_ID_RE.test(eventId)) throw new QqRuntimeError('event id invalid');
  return eventId;
}

function loadState(statePath) {
  try {
    const stat = fs.lstatSync(statePath);
    if (stat.isSymbolicLink() || !stat.isFile()) throw new QqRuntimeError('state unavailable');
    const state = JSON.parse(fs.readFileSync(statePath, 'utf8'));
    if (!state || typeof state !== 'object' || typeof state.event_id !== 'string'
      || typeof state.target !== 'string' || typeof state.text_sha256 !== 'string'
      || !['attempting', 'accepted', 'unknown'].includes(state.status)) {
      throw new QqRuntimeError('state unavailable');
    }
    return state;
  } catch (error) {
    if (error instanceof QqRuntimeError) throw error;
    if (error?.code === 'ENOENT') return null;
    throw new QqRuntimeError('state unavailable');
  }
}

function prepareStateDir(root) {
  const stateDir = path.join(root, 'qq-state');
  try {
    fs.mkdirSync(stateDir, { recursive: true });
    if (fs.lstatSync(stateDir).isSymbolicLink() || !withinRoot(root, fs.realpathSync(stateDir))) {
      throw new QqRuntimeError('state path unavailable');
    }
    return stateDir;
  } catch (error) {
    if (error instanceof QqRuntimeError) throw error;
    throw new QqRuntimeError('state path unavailable');
  }
}

function existingStateDir(root) {
  const stateDir = path.join(root, 'qq-state');
  try {
    const stat = fs.lstatSync(stateDir);
    if (stat.isSymbolicLink() || !stat.isDirectory() || !withinRoot(root, fs.realpathSync(stateDir))) {
      throw new QqRuntimeError('state path unavailable');
    }
    return stateDir;
  } catch (error) {
    if (error?.code === 'ENOENT') return null;
    if (error instanceof QqRuntimeError) throw error;
    throw new QqRuntimeError('state path unavailable');
  }
}

function inspectInbox(root) {
  const inboxDir = path.join(root, 'qq-inbox');
  const inboxPath = path.join(inboxDir, INBOX_NAME);
  try {
    const dirStat = fs.lstatSync(inboxDir);
    if (dirStat.isSymbolicLink() || !dirStat.isDirectory() || !withinRoot(root, fs.realpathSync(inboxDir))) {
      throw new QqRuntimeError('inbox path unavailable');
    }
  } catch (error) {
    if (error?.code === 'ENOENT') return { pending: false, inboxDir, inboxPath };
    if (error instanceof QqRuntimeError) throw error;
    throw new QqRuntimeError('inbox path unavailable');
  }
  try {
    const fileStat = fs.lstatSync(inboxPath);
    if (fileStat.isSymbolicLink() || !fileStat.isFile()) throw new QqRuntimeError('inbox path unavailable');
    return { pending: true, inboxDir, inboxPath };
  } catch (error) {
    if (error?.code === 'ENOENT') return { pending: false, inboxDir, inboxPath };
    if (error instanceof QqRuntimeError) throw error;
    throw new QqRuntimeError('inbox path unavailable');
  }
}

function writeInboxExclusive(root, payload) {
  const inbox = inspectInbox(root);
  if (inbox.pending) return { status: 'pending' };
  try {
    fs.mkdirSync(inbox.inboxDir, { recursive: true });
    const dirStat = fs.lstatSync(inbox.inboxDir);
    if (dirStat.isSymbolicLink() || !dirStat.isDirectory() || !withinRoot(root, fs.realpathSync(inbox.inboxDir))) {
      throw new QqRuntimeError('inbox path unavailable');
    }
  } catch (error) {
    if (error instanceof QqRuntimeError) throw error;
    throw new QqRuntimeError('inbox path unavailable');
  }

  const temporaryPath = path.join(inbox.inboxDir, `.first-private-input.${process.pid}.${Date.now()}.tmp`);
  let fd;
  try {
    fd = fs.openSync(temporaryPath, 'wx', 0o600);
    fs.writeFileSync(fd, `${JSON.stringify(payload)}\n`, 'utf8');
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = undefined;
    try {
      fs.linkSync(temporaryPath, inbox.inboxPath);
    } catch (error) {
      if (error?.code === 'EEXIST') return { status: 'pending' };
      throw error;
    }
    return { status: 'captured', message_id: payload.message_id };
  } catch (error) {
    if (error instanceof QqRuntimeError) throw error;
    throw new QqRuntimeError('inbox write failed');
  } finally {
    if (fd !== undefined) {
      try { fs.closeSync(fd); } catch {}
    }
    try { fs.unlinkSync(temporaryPath); } catch {}
  }
}

function statePathFor(root, eventId) {
  return path.join(root, 'qq-state', `${eventId}.json`);
}

function writeNewAttempt(statePath, state) {
  let fd;
  try {
    fd = fs.openSync(statePath, 'wx', 0o600);
    fs.writeFileSync(fd, `${JSON.stringify(state)}\n`, 'utf8');
    fs.fsyncSync(fd);
    return true;
  } catch (error) {
    if (fd !== undefined) {
      try { fs.closeSync(fd); } catch {}
    }
    if (error?.code === 'EEXIST') return false;
    throw new QqRuntimeError('state write failed');
  } finally {
    if (fd !== undefined) {
      try { fs.closeSync(fd); } catch {}
    }
  }
}

function replaceStateAtomically(statePath, state) {
  const tempPath = `${statePath}.${process.pid}.${Date.now()}.tmp`;
  try {
    const fd = fs.openSync(tempPath, 'wx', 0o600);
    try {
      fs.writeFileSync(fd, `${JSON.stringify(state)}\n`, 'utf8');
      fs.fsyncSync(fd);
    } finally {
      fs.closeSync(fd);
    }
    fs.renameSync(tempPath, statePath);
  } catch {
    try { fs.unlinkSync(tempPath); } catch {}
    throw new QqRuntimeError('state update failed');
  }
}

async function createProductionTransport() {
  const sdk = await import(SDK_URL);
  const client = new sdk.SnowLumaWebSocketClient({
    url: WS_URL,
    reconnect: false,
    requestTimeoutMs: 5000,
  });
  return {
    async connect() { await client.connect(); },
    async getLoginInfo() { return client.getLoginInfo(); },
    async sendPrivateMessage(userId, payload) {
      const message=typeof payload==='string'?sdk.text(payload):buildPrivateImagePayload(payload,sdk);
      return client.sendPrivateMessage(userId, message, { autoEscape: typeof payload==='string' });
    },
    onPrivateMessage(handler) {
      return client.onPrivateMessage((event) => handler(event));
    },
    close() { client.close(); },
  };
}

function loginMatches(login, config) {
  return !!login && String(login.user_id) === config.bot_qq;
}

async function withVerifiedClient(config, transportFactory, action, { classifySend = false } = {}) {
  let client;
  try {
    client = await transportFactory();
    await client.connect();
    const login = await client.getLoginInfo();
    const matches = loginMatches(login, config);
    return await action(client, login, matches);
  } catch {
    return classifySend
      ? { status: 'error', error: 'transport unavailable', send_state: 'not_started', safe_reason: 'preflight_transport_unavailable' }
      : { status: 'error', error: 'transport unavailable' };
  } finally {
    try { client?.close?.(); } catch {}
  }
}

function identityResult(login, matches) {
  const id = login && Number.isSafeInteger(Number(login.user_id)) ? String(login.user_id) : '';
  return {
    status: matches ? 'identified' : 'identity_mismatch',
    nickname: typeof login?.nickname === 'string' ? login.nickname : '',
    bot_suffix: id ? id.slice(-4) : '',
    matches,
  };
}

function classifyDuplicate(existing, eventId, target, textHash) {
  if (!existing) return null;
  if (existing.event_id !== eventId || existing.target !== target || existing.text_sha256 !== textHash) {
    return { status: 'conflict', error: 'event id already used for different target or text' };
  }
  const sendState=['not_started','rejected','accepted','unconfirmed'].includes(existing.send_state)
    ? existing.send_state : existing.status==='accepted'?'accepted':'unconfirmed';
  return { status: 'duplicate', prior_status: existing.status, message_id: existing.message_id,
    send_state:sendState,safe_reason:sendState==='unconfirmed'?'prior_send_unconfirmed':'prior_action_terminal' };
}

function cleanInboundText(value) {
  if (typeof value !== 'string') return '';
  const clean = value.replace(CQ_RE, '');
  const chars = Array.from(clean);
  return chars.length > MAX_TEXT_CHARS ? chars.slice(0, MAX_TEXT_CHARS).join('') : clean;
}

function isAllowedInbound(event, config) {
  return !!event
    && event.post_type === 'message'
    && event.message_type === 'private'
    && String(event.self_id) === config.bot_qq
    && String(event.user_id) === config.master_qq
    && String(event.user_id) !== config.bot_qq
    && event.group_id === undefined
    && (event.sender?.user_id === undefined || String(event.sender.user_id) === config.master_qq)
    && Number.isSafeInteger(Number(event.message_id))
    && typeof event.raw_message === 'string';
}

export async function execute(
  { root: rootPath, sessionId, command, eventId, textFile, artifactFile, artifactSha256, stickerMessage, seconds, maxEvents,
    beforeSend = () => true },
  transportFactory = createProductionTransport,
  onListenerReady = () => {},
) {
  let root,config;
  try {
    root = resolveRoot(rootPath);
    config = readConfig(root, sessionId);
  } catch {
    if(command==='send')return {status:'rejected',send_state:'not_started',safe_reason:'preflight_config_unavailable'};
    throw new QqRuntimeError('root or config unavailable');
  }
  if (!config) return command==='send'
    ? {status:'rejected',send_state:'not_started',safe_reason:'preflight_session_mismatch'} : {};
  if (transportFactory === createProductionTransport && isolatedQqProfile(root)) {
    if (command === 'send') return {status:'rejected',send_state:'not_started',safe_reason:'preflight_isolated_profile'};
    throw new QqRuntimeError('isolated profile requires an injected transport');
  }
  try {
    if (!['identity', 'send', 'listen', 'capture'].includes(command)) throw new QqRuntimeError('command invalid');

    if (command === 'capture') {
      const duration = Number(seconds ?? MAX_CAPTURE_SECONDS);
      if (!Number.isInteger(duration) || duration < 1 || duration > MAX_CAPTURE_SECONDS) {
        throw new QqRuntimeError('capture bounds invalid');
      }
      if (inspectInbox(root).pending) return { status: 'pending' };
      if (!config.enabled) return { status: 'disabled' };
      return await withVerifiedClient(config, transportFactory, async (client, _login, matches) => {
        if (!matches) return { status: 'identity_mismatch' };
        return await new Promise((resolve, reject) => {
          let settled = false;
          let unsubscribe = () => {};
          const finish = (result, error = null) => {
            if (settled) return;
            settled = true;
            clearTimeout(timer);
            try { unsubscribe?.(); } catch {}
            if (error) reject(error);
            else resolve(result);
          };
          const timer = setTimeout(() => finish({ status: 'timeout' }), duration * 1000);
          try {
            const registered = client.onPrivateMessage((event) => {
              if (settled) return;
              if (!isAllowedInbound(event, config)) return;
              const text = cleanInboundText(event.raw_message);
              if (!text.trim()) return;
              const payload = {
                message_id: Number(event.message_id),
                text,
                received_at: new Date().toISOString(),
                thread_id: config.thread_id,
                bot_qq: config.bot_qq,
                master_qq: config.master_qq,
              };
              try {
                finish(writeInboxExclusive(root, payload));
              } catch {
                finish({ status: 'error', error: 'inbox write failed' });
              }
            });
            unsubscribe = registered;
            onListenerReady(LISTENER_READY_MARKER);
            if (settled) {
              try { unsubscribe?.(); } catch {}
            }
          } catch {
            finish(null, new QqRuntimeError('listener unavailable'));
          }
        });
      });
    }

    if (!config.enabled) return command === 'send'
      ? { status: 'disabled', send_state: 'not_started', safe_reason: 'sender_disabled' }
      : { status: 'disabled' };

    if (command === 'identity') {
      return await withVerifiedClient(config, transportFactory, async (_client, login, matches) => identityResult(login, matches));
    }

    if (command === 'send') {
      if (typeof beforeSend !== 'function')return {status:'rejected',send_state:'not_started',safe_reason:'preflight_guard_invalid'};
      let plainText,sticker,artifact;
      try {
        validateEventId(eventId);
        plainText = typeof textFile==='string'&&textFile ? readTextFile(root, textFile) : '';
        sticker = stickerMessage === undefined ? undefined : resolveSticker(root, sessionId, stickerMessage);
        if (stickerMessage !== undefined && (!sticker || artifactFile || textFile)) {
          return {status:'rejected',send_state:'not_started',safe_reason:'preflight_invalid_sticker'};
        }
        artifact = sticker ? {path:sticker.filePath,sha256:sticker.sha256}
          : artifactFile ? readImageArtifact(root, artifactFile, artifactSha256, config) : null;
        if(!plainText.trim()&&!artifact)throw new QqRuntimeError('send payload empty');
      } catch {
        return {status:'rejected',send_state:'not_started',safe_reason:'preflight_payload_invalid'};
      }
      const artifactSha256Value=artifact?.sha256??null;
      const textDigest=createHash('sha256').update(plainText,'utf8').digest('hex');
      const textHash=artifact?createHash('sha256').update(`image\0${textDigest}\0${artifactSha256Value}`,'utf8').digest('hex'):textDigest;
      try {
        const stateDir = existingStateDir(root);
        if (stateDir) {
          const statePath = statePathFor(root, eventId);
          const duplicate = classifyDuplicate(loadState(statePath), eventId, config.master_qq, textHash);
          if (duplicate) return duplicate;
        }
      } catch {
        return {status:'rejected',send_state:'not_started',safe_reason:'preflight_ledger_unavailable'};
      }
      return await withVerifiedClient(config, transportFactory, async (client, _login, matches) => {
        if (!matches) return { status: 'identity_mismatch', send_state:'not_started', safe_reason:'preflight_identity_mismatch' };
        if (beforeSend() !== true) return { status: 'rejected', error: 'source no longer current', send_state:'not_started', safe_reason:'preflight_source_not_current' };
        let actualStatePath,attempt;
        try {
          const actualStateDir = prepareStateDir(root);
          actualStatePath = path.join(actualStateDir, `${eventId}.json`);
          attempt = {
            event_id: eventId,
            target: config.master_qq,
            text_sha256: textHash,
            ...(artifact?{payload_kind:'image',artifact_sha256:artifactSha256Value}:{}),
            status: 'attempting',
            created_at: new Date().toISOString(),
          };
          if (!writeNewAttempt(actualStatePath, attempt)) {
            const existing = loadState(actualStatePath);
            const duplicate=classifyDuplicate(existing, eventId, config.master_qq, textHash);
            return duplicate ?? { status: 'unknown', error: 'event state exists but cannot be read', send_state:'unconfirmed', safe_reason:'ledger_state_unreadable' };
          }
        } catch {
          return {status:'rejected',send_state:'not_started',safe_reason:'preflight_ledger_unavailable'};
        }
        let response;
        try {
          const payload=artifact?{text:plainText,filePath:artifact.path}:plainText;
          response = await client.sendPrivateMessage(Number(config.master_qq), payload);
        } catch (error) {
          if(['SnowLumaApiError','SnowLumaAuthError'].includes(error?.name)) {
            try { replaceStateAtomically(actualStatePath, { ...attempt, status: 'unknown', send_state:'rejected' }); } catch {}
            return {status:'rejected',send_state:'rejected',safe_reason:'qq_api_rejected'};
          }
          try { replaceStateAtomically(actualStatePath, { ...attempt, status: 'unknown', send_state:'unconfirmed' }); } catch {}
          return { status: 'unknown', error: 'send outcome unknown', send_state:'unconfirmed', safe_reason:'qq_transport_unconfirmed' };
        }
        const messageId = response?.message_id;
        if (!Number.isSafeInteger(messageId)) {
          try { replaceStateAtomically(actualStatePath, { ...attempt, status: 'unknown', send_state:'unconfirmed' }); } catch {}
          return { status: 'unknown', error: 'send acceptance unconfirmed', send_state:'unconfirmed', safe_reason:'qq_acceptance_unconfirmed' };
        }
        try {
          replaceStateAtomically(actualStatePath, { ...attempt, status: 'accepted', send_state:'accepted', message_id: messageId });
        } catch {
          return { status: 'unknown', error: 'acceptance recorded incompletely', send_state:'unconfirmed', safe_reason:'qq_acceptance_recording_incomplete' };
        }
        return { status: 'accepted', message_id: messageId, send_state:'accepted', safe_reason:'qq_message_id_received' };
      },{classifySend:true});
    }

    const duration = Number(seconds);
    const limit = Number(maxEvents);
    if (!Number.isInteger(duration) || duration < 1 || duration > MAX_LIST_SECONDS
      || !Number.isInteger(limit) || limit < 1 || limit > MAX_LIST_EVENTS) {
      throw new QqRuntimeError('listen bounds invalid');
    }
    return await withVerifiedClient(config, transportFactory, async (client, _login, matches) => {
      if (!matches) return { status: 'identity_mismatch' };
      const messages = [];
      const seenIds = new Set();
      await new Promise((resolve, reject) => {
        let settled = false;
        let unsubscribe = () => {};
        const finish = (error = null) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          try { unsubscribe?.(); } catch {}
          if (error) reject(error);
          else resolve();
        };
        const timer = setTimeout(() => finish(), duration * 1000);
        try {
          const registered = client.onPrivateMessage((event) => {
            if (settled) return;
            if (!isAllowedInbound(event, config)) return;
            const id = Number(event.message_id);
            if (seenIds.has(id)) return;
            seenIds.add(id);
            const cleaned = cleanInboundText(event.raw_message);
            if (!cleaned) return;
            const fullLength = Array.from(event.raw_message.replace(CQ_RE, '')).length;
            messages.push({ message_id: id, text: cleaned, truncated: fullLength > MAX_TEXT_CHARS });
            if (messages.length >= limit) finish();
          });
          unsubscribe = registered;
          onListenerReady(LISTENER_READY_MARKER);
          if (settled) {
            try { unsubscribe?.(); } catch {}
          }
        } catch {
          finish(new QqRuntimeError('listener unavailable'));
        }
      });
      return { status: 'listened', messages };
    });
  } catch (error) {
    return { status: 'error', error: error instanceof QqRuntimeError ? error.message : 'operation unavailable' };
  }
}

function parseCli(argv) {
  const result = { root: null, sessionId: null, command: null };
  const values = new Map([
    ['--root', 'root'], ['--session-id', 'sessionId'], ['--event-id', 'eventId'],
    ['--text-file', 'textFile'], ['--seconds', 'seconds'], ['--max-events', 'maxEvents'],
  ]);
  for (let index = 0; index < argv.length; index += 1) {
    const token = argv[index];
    if (values.has(token)) {
      const value = argv[index + 1];
      if (value === undefined || value.startsWith('--')) throw new QqRuntimeError(`missing value for ${token}`);
      result[values.get(token)] = value;
      index += 1;
    } else if (!result.command && ['identity', 'send', 'listen', 'capture'].includes(token)) {
      result.command = token;
    } else {
      throw new QqRuntimeError('arguments invalid');
    }
  }
  if (!result.root || !result.sessionId || !result.command) throw new QqRuntimeError('arguments incomplete');
  return result;
}

async function main() {
  try {
    const args = parseCli(process.argv.slice(2));
    const readyMarker = readyMarkerForCommand(args.command);
    const result = await execute(args, createProductionTransport, readyMarker);
    process.stdout.write(`${JSON.stringify(result)}\n`);
    process.exitCode = result.status === 'error' ? 2 : 0;
  } catch (error) {
    process.stdout.write(`${JSON.stringify({ status: 'error', error: error instanceof QqRuntimeError ? error.message : 'operation unavailable' })}\n`);
    process.exitCode = 2;
  }
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? '').href) {
  await main();
}
