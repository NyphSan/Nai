import { normalizeInbound } from "./companion_inbound_message.mjs";
import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { randomUUID } from "node:crypto";

const ENDPOINT = "ws://127.0.0.1:3001/";
const MAX_FETCH_MESSAGES = 6;
const MAX_CONTEXT_MESSAGES = 5;
const MAX_TEXT_CHARS = 1200;
const MAX_TIMEOUT_MS = 8000;

const unavailable = (reason) => ({ status: "unavailable", reason, messages: [] });

function id(value) {
  if (typeof value === "number" && Number.isSafeInteger(value)) return value;
  if (typeof value === "string" && /^-?\d+$/.test(value)) {
    const n = Number(value);
    if (Number.isSafeInteger(n)) return n;
  }
  return null;
}

function textFrom(row) {
  let text = "";
  if (typeof row.raw_message === "string") {
    // CQ markup can carry image, file, and other non-text payloads. Remove the
    // complete segment; retain only surrounding literal text.
    text = row.raw_message.replace(/\[CQ:[^\]]*\]/gi, "");
  } else if (typeof row.message === "string") {
    text = row.message.replace(/\[CQ:[^\]]*\]/gi, "");
  } else if (Array.isArray(row.message)) {
    text = row.message
      .filter((part) => part && part.type === "text" && part.data && typeof part.data.text === "string")
      .map((part) => part.data.text)
      .join("");
  }
  return text.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, "").trim();
}

function normalize(rows, { ownerId, botId, startedAt, anchorId, now, currentMessageId, currentTime, allowMessage }) {
  const valid = [];
  const seen = new Set();
  for (const [sourceIndex, row] of rows.entries()) {
    if (!row || typeof row !== "object" || Array.isArray(row)) continue;
    if (row.message_type !== "private" || Object.hasOwn(row, "group_id")) continue;
    const senderId = id(row.sender?.user_id);
    if (senderId !== ownerId && senderId !== botId) continue;
    // The history request is peer-scoped. Any explicit peer/target metadata
    // must remain within that same two-party conversation.
    const peerId = id(row.user_id);
    const targetId = row.target_id === undefined ? null : id(row.target_id);
    if (peerId !== null && peerId !== ownerId && peerId !== botId) continue;
    if (row.target_id !== undefined && targetId !== ownerId && targetId !== botId) continue;
    const messageId = id(row.message_id);
    const time = typeof row.time === "number" && Number.isSafeInteger(row.time) ? row.time : null;
    if (messageId === null || time === null || time < startedAt || (time === startedAt && messageId !== anchorId) || time > now) continue;
    if (currentMessageId !== null && messageId === currentMessageId) continue;
    if (currentTime !== null && time > currentTime) continue;
    if (seen.has(messageId)) continue;
    if (allowMessage && !allowMessage({ role: senderId === botId ? "assistant" : "user", message_id: messageId, time })) continue;
    const content = textFrom(row);
    if (!content || Array.from(content).length > MAX_TEXT_CHARS) continue;
    seen.add(messageId);
    valid.push({ role: senderId === botId ? "assistant" : "user", content, message_id: messageId, time, sourceIndex });
  }
  // QQ message IDs are not chronological. Keep the API's source order for
  // equal-second rows, and use timestamps only to order distinct seconds.
  valid.sort((a, b) => a.time - b.time || a.sourceIndex - b.sourceIndex);
  return valid.slice(-MAX_CONTEXT_MESSAGES).map(({ sourceIndex, ...message }) => message);
}

function withTimeout(promise, deadline) {
  const remaining = deadline - Date.now();
  if (remaining <= 0) return Promise.reject(new Error("timeout"));
  let timer;
  return Promise.race([
    Promise.resolve(promise),
    new Promise((_, reject) => { timer = setTimeout(() => reject(new Error("timeout")), remaining); }),
  ]).finally(() => clearTimeout(timer));
}

function successfulEnvelope(value) {
  return value && typeof value === "object" && value.status === "ok" && value.retcode === 0;
}

/**
 * Read at most six recent messages from the single configured private peer.
 * createClient is called only after every local ownership/scope gate passes.
 * No credentials or configuration files are read by this module.
 */
export async function readRecentPrivateHistory({
  ownerConfig,
  historyConfig,
  currentThreadId,
  currentMessage,
  createClient,
  nowEpochSeconds = Math.floor(Date.now() / 1000),
  timeoutMs = MAX_TIMEOUT_MS,
  allowMessage = null,
} = {}) {
  if (!ownerConfig || ownerConfig.enabled !== true || !historyConfig || historyConfig.enabled !== true) return unavailable("disabled_or_missing_config");
  if (typeof currentThreadId !== "string" || currentThreadId !== historyConfig.thread_id) return unavailable("thread_scope_mismatch");
  const ownerId = id(ownerConfig.owner_user_id);
  const botId = id(ownerConfig.bot_user_id);
  const startedAt = Number(historyConfig.started_at_epoch_seconds);
  const anchorId = id(historyConfig.start_message_id);
  if (ownerId === null || botId === null || ownerId <= 0 || botId <= 0 || ownerId === botId ||
      !Number.isSafeInteger(startedAt) || startedAt <= 0 || anchorId === null ||
      !currentMessage || currentMessage.message_type !== "private" ||
      id(currentMessage.user_id) !== ownerId || typeof createClient !== "function") {
    return unavailable("invalid_owner_or_scope");
  }
  const currentMessageId = id(currentMessage.message_id);
  if (currentMessageId === null || currentMessageId === 0) return unavailable("invalid_current_message_id");
  // Anchor is required as an explicit onboarding boundary, even though the
  // zero-anchor query asks the API for the newest page.
  if (anchorId === 0 || !Number.isSafeInteger(nowEpochSeconds) || nowEpochSeconds < startedAt) return unavailable("invalid_time_boundary");
  const currentTime = Number.isSafeInteger(currentMessage.time) ? currentMessage.time : null;
  const budget = Math.min(MAX_TIMEOUT_MS, Math.max(1, Number.isFinite(timeoutMs) ? Math.floor(timeoutMs) : MAX_TIMEOUT_MS));
  const deadline = Date.now() + budget;
  let client;
  try {
    client = createClient({ url: ENDPOINT, reconnect: false });
    if (!client || typeof client.connect !== "function" || typeof client.request !== "function" || typeof client.close !== "function") {
      return unavailable("client_unavailable");
    }
    await withTimeout(client.connect(), deadline);
    const login = await withTimeout(client.request("get_login_info", {}), deadline);
    if (!successfulEnvelope(login) || id(login.data?.user_id) !== botId) return unavailable("identity_unverified");
    const response = await withTimeout(client.request("get_friend_msg_history", {
      user_id: ownerId,
      message_id: currentMessageId,
      count: MAX_FETCH_MESSAGES,
      reverse_order: true,
    }), deadline);
    if (!successfulEnvelope(response) || !Array.isArray(response.data?.messages)) return unavailable("history_unavailable");
    return { status: "ok", messages: normalize(response.data.messages, { ownerId, botId, startedAt, anchorId, now: nowEpochSeconds, currentMessageId, currentTime, allowMessage }) };
  } catch (error) {
    return unavailable(error?.message === "timeout" ? "timeout" : "transport_error");
  } finally {
    if (client && typeof client.close === "function") {
      try { client.close(); } catch { /* best-effort local socket cleanup */ }
    }
  }
}

export const companionHistoryLimits = Object.freeze({ maxFetchedMessages: MAX_FETCH_MESSAGES, maxContextMessages: MAX_CONTEXT_MESSAGES, maxTextChars: MAX_TEXT_CHARS, maxTimeoutMs: MAX_TIMEOUT_MS, endpoint: ENDPOINT });

function sdkIdentity(value) {
  return typeof value === "string" || typeof value === "number" && Number.isSafeInteger(value)
    ? String(value).trim() : "";
}

function unwrapSdkData(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  if (Object.hasOwn(value, "data")) {
    if (value.status !== undefined && (value.status !== "ok" || value.retcode !== 0)) return null;
    value = value.data;
  }
  return value && typeof value === "object" && !Array.isArray(value) ? value : null;
}

function normalizedSegments(scope, rawSegments, senderId, time = 1) {
  const idValue = Number.isSafeInteger(Number(time)) && Number(time) !== 0 ? Number(time) : 1;
  const event = { post_type: "message", message_type: scope.kind, self_id: scope.botId,
    message_id: idValue, time: idValue, user_id: scope.kind === "private" ? scope.conversationId : senderId,
    sender: { user_id: scope.kind === "private" ? scope.conversationId : senderId },
    ...(scope.kind === "group" ? { group_id: scope.conversationId } : {}),
    ...(Array.isArray(rawSegments) ? { message: rawSegments } : typeof rawSegments === "string" ? { raw_message: rawSegments } : {}) };
  const envelope = normalizeInbound(event, scope);
  return envelope.status === "ok" ? envelope : null;
}

/** Build a read-only resolver over the worker's already connected SDK client. */
export function createScopedInboundResolver({ client, scope, cacheRoots = [] } = {}) {
  if (!client || typeof client.getMessage !== "function" || typeof client.getForwardMessage !== "function"
      || typeof client.getImage !== "function" || typeof client.getRecord !== "function"
      || typeof scope?.sessionId !== "string" || !["group", "private"].includes(scope.kind)) {
    throw new TypeError("media_resolver_unavailable");
  }
  const conversationId = sdkIdentity(scope.conversationId);
  const botId = sdkIdentity(scope.botId);
  if (!conversationId || !botId) throw new TypeError("media_resolver_scope_invalid");
  const fixedScope = Object.freeze({ sessionId: scope.sessionId, kind: scope.kind, conversationId, botId });
  const identity = value => typeof value === "string" || Number.isSafeInteger(value) ? String(value) : "";
  const publicUrl = value => typeof value === "string" && /^https?:\/\//i.test(value.trim());
  const requestOptions = opts => ({ timeoutMs: Math.max(1, Math.min(5000, Number.isFinite(opts?.timeoutMs) ? Math.floor(opts.timeoutMs) : 5000)), ...(opts?.signal ? { signal: opts.signal } : {}) });
  const fileRef = data => {
    for (const key of ["file_id", "forward_id", "res_id", "id", "file"]) {
      const value = data?.[key];
      if ((typeof value === "string" || Number.isSafeInteger(value)) && String(value).trim()) return value;
    }
    return null;
  };
  const checkedUrl = async value => {
    const data = unwrapSdkData(value);
    if (publicUrl(data?.url)) return { url: data.url };
    if (typeof data?.file === "string") return { path: data.file };
    if (typeof data?.path === "string") return { path: data.path };
    return null;
  };
  return {
    cacheRoots: cacheRoots.slice(),
    async getMessage(messageId, opts = {}) {
      const wanted = String(messageId ?? "");
      if (!/^-?\d{1,20}$/.test(wanted)) return null;
      try {
        const raw = unwrapSdkData(await client.getMessage(Number(wanted), requestOptions(opts)));
        if (!raw || identity(raw.message_id) !== wanted || raw.message_type !== fixedScope.kind) return null;
        if (fixedScope.kind === "group") {
          if (identity(raw.group_id) !== fixedScope.conversationId) return null;
        } else {
          if (raw.group_id !== undefined && raw.group_id !== null) return null;
          const candidates=[raw.user_id,raw.target_id,raw.sender?.user_id].map(identity).filter(value=>value!==""&&value!=="0");
          // Every explicit non-zero private endpoint must name this peer or this bot,
          // and at least one endpoint must positively identify the scoped peer.
          if (!candidates.includes(fixedScope.conversationId)
              || candidates.some(value=>value!==fixedScope.conversationId&&value!==fixedScope.botId)) return null;
          const sender = identity(raw.sender?.user_id ?? raw.user_id);
          if (![fixedScope.conversationId, fixedScope.botId].includes(sender)) return null;
        }
        const senderId = identity(raw.sender?.user_id ?? raw.user_id);
        if (opts?.allowQuotedMessage && !opts.allowQuotedMessage(wanted, raw.time, senderId)) return null;
        const normalized = normalizedSegments(fixedScope, raw.message ?? raw.raw_message, senderId, raw.message_id);
        if (!normalized) return null;
        return { scope: fixedScope, sourceMessageId: Number(raw.message_id),
          ...(Number.isSafeInteger(raw.time) && raw.time > 0 ? { sourceOccurredAt: raw.time } : {}),
          ownText: normalized.ownText, segments: normalized.segments };
      } catch { return null; }
    },
    async getForward(forwardId, opts = {}) {
      const wanted = String(forwardId ?? "");
      if (!wanted || wanted.length > 160) return null;
      try {
        const raw = unwrapSdkData(await client.getForwardMessage({ id: wanted }, requestOptions(opts)));
        const source = Array.isArray(raw?.messages) ? raw.messages : Array.isArray(raw?.nodes) ? raw.nodes : null;
        if (!source) return null;
        const nodes = [];
        for (const node of source.slice(0, 21)) {
          if (!node || typeof node !== "object" || Array.isArray(node)) continue;
          const senderId = identity(node.sender?.user_id ?? node.user_id ?? node.uin);
          const senderName = String(node.sender?.nickname ?? node.senderName ?? node.name ?? senderId ?? "?").slice(0, 80);
          const rawContent = node.content ?? node.message ?? "";
          const normalized = normalizedSegments(fixedScope, rawContent, fixedScope.kind === "private" ? fixedScope.conversationId : senderId, node.time);
          const segments = normalized?.segments ?? [];
          const content = typeof rawContent === "string" ? rawContent.slice(0, 1200)
            : segments.filter(part => part.type === "text").map(part => String(part.data?.text ?? "")).join("").slice(0, 1200);
          const nested = Array.isArray(node.forwardIds) ? [...new Set(node.forwardIds.map(value=>typeof value==='object'?(value.id??value.res_id??value.forward_id):value).filter(value=>typeof value==='string'||Number.isSafeInteger(value)))].slice(0,20) : [];
          nodes.push({ senderId, senderName, time: String(node.time ?? "").slice(0, 40), content, segments, forwardIds: nested });
        }
        return { nodes };
      } catch { return null; }
    },
    async getImage(data, opts = {}) {
      if (publicUrl(data?.url)) return { url: data.url };
      const ref = fileRef(data);
      if (ref === null) return null;
      try { return await checkedUrl(await client.getImage({ file: ref }, requestOptions(opts))); } catch { return null; }
    },
    async getRecord(data, opts = {}) {
      const ref = fileRef(data);
      if (ref === null) return null;
      try { return await checkedUrl(await client.getRecord({ file: ref, out_format: "wav" }, requestOptions(opts))); }
      catch { return null; }
    },
    async getFile(data, type, opts = {}) {
      if (publicUrl(data?.url)) return { url: data.url };
      if(type==='video')return null; // OneBot group/private file URL actions do not resolve short-video clips.
      const ref = fileRef(data);
      if (ref === null) return null;
      try {
        if (fixedScope.kind === "group") {
          if (typeof client.getGroupFileUrl !== "function") return null;
          return await checkedUrl(await client.getGroupFileUrl(Number(fixedScope.conversationId), ref,
            { busid: Number.isSafeInteger(Number(data?.busid)) ? Number(data.busid) : 102, ...requestOptions(opts) }));
        }
        if (typeof client.getPrivateFileUrl !== "function") return null;
        const fileHash = typeof data?.file_hash === "string" ? data.file_hash : typeof data?.hash === "string" ? data.hash : "";
        return await checkedUrl(await client.getPrivateFileUrl(Number(fixedScope.conversationId), ref, fileHash, requestOptions(opts)));
      } catch { return null; }
    },
  };
}

export function inboundManifestRelativePath(envelope) {
  const scope=envelope?.scope;
  if(envelope?.schema!=="companion-inbound-v1"||!scope||!Number.isSafeInteger(envelope.messageId))throw new TypeError("inbound_envelope_invalid");
  const key=createHash("sha256").update(`${scope.sessionId}|${scope.kind}|${scope.conversationId}|${scope.botId}|${envelope.messageId}`).digest("hex").slice(0,40);
  return path.posix.join("staging","inbound-media",key,"manifest.json");
}

/** Persist the scoped B manifest and colocate verified localImage snapshots for M's strict loader. */
export function persistInboundMediaManifest(root, envelope, manifest) {
  const relative=inboundManifestRelativePath(envelope),target=path.join(root,...relative.split("/")),base=path.dirname(target);
  const rootPath=path.resolve(root);if(fs.realpathSync(rootPath)!==rootPath)throw new Error("media_root_invalid");
  let dir=rootPath;
  for(const part of relative.split("/").slice(0,-1)){
    dir=path.join(dir,part);if(!fs.existsSync(dir))fs.mkdirSync(dir,{recursive:false,mode:0o700});
    const stat=fs.lstatSync(dir);if(!stat.isDirectory()||stat.isSymbolicLink()||fs.realpathSync(dir)!==dir)throw new Error("media_cache_path_invalid");
  }
  const scope=envelope.scope;
  if(!manifest||manifest.schema!=="companion-input-media-v1"||manifest.messageId!==envelope.messageId||!manifest.scope
      ||["sessionId","kind","conversationId","botId"].some(key=>String(manifest.scope[key])!==String(scope[key])))
    manifest={schema:"companion-input-media-v1",scope,messageId:envelope.messageId,contextText:"",items:[{kind:"message",status:"unavailable",code:"MEDIA_PREPARE_FAILED"}],inputs:[]};
  const safeInputs=[],drawingImageSources=[];
  for(const [index,input] of (Array.isArray(manifest.inputs)?manifest.inputs:[]).entries()){
    if(input?.type!=="localImage"||typeof input.path!=="string"||!/^([0-9a-f]{64})$/i.test(input.sha256??"")
        ||!Number.isSafeInteger(input.bytes)||input.bytes<1||input.bytes>10*1024*1024)continue;
    const sourceRel=input.path.replaceAll("\\","/");if(sourceRel.startsWith("/")||sourceRel.split("/").some(part=>part===".."||!part))continue;
    const source=path.resolve(rootPath,...sourceRel.split("/"));const sourceWithin=path.relative(base,source);
    if(!sourceWithin||sourceWithin===".."||sourceWithin.startsWith(`..${path.sep}`)||path.isAbsolute(sourceWithin))continue;
    let sourceDir=base,valid=true;
    for(const part of sourceWithin.split(path.sep)){sourceDir=path.join(sourceDir,part);try{const stat=fs.lstatSync(sourceDir);if(stat.isSymbolicLink()||part!==sourceWithin.split(path.sep).at(-1)&&!stat.isDirectory()){valid=false;break;}}catch{valid=false;break;}}
    if(!valid)continue;
    let bytes;try{const stat=fs.lstatSync(source);if(!stat.isFile()||stat.isSymbolicLink()||stat.size!==input.bytes)continue;bytes=fs.readFileSync(source);}catch{continue;}
    const digest=createHash("sha256").update(bytes).digest("hex");if(digest!==input.sha256.toLowerCase())continue;
    const ext=bytes.subarray(0,8).equals(Buffer.from([137,80,78,71,13,10,26,10]))?".png":bytes[0]===255&&bytes[1]===216&&bytes[2]===255?".jpg":null;
    if(!ext)continue;
    const name=`native-${digest}${ext}`,destination=path.join(base,name);
    try{fs.writeFileSync(destination,bytes,{flag:"wx",mode:0o600});}catch(error){if(error.code!=="EEXIST")continue;try{const stat=fs.lstatSync(destination);if(!stat.isFile()||stat.isSymbolicLink()||stat.size!==input.bytes)continue;const prior=fs.readFileSync(destination);if(createHash("sha256").update(prior).digest("hex")!==digest)continue;}catch{continue;}}
    safeInputs.push({type:"localImage",path:path.relative(rootPath,destination).split(path.sep).join("/"),sha256:digest,bytes:bytes.length});
    drawingImageSources.push(["attachment","quote"].includes(input.drawingSource)?input.drawingSource:null);
    if(safeInputs.length>=6)break;
  }
  if(Array.isArray(manifest.inputs)&&safeInputs.length<manifest.inputs.length){
    manifest.items=Array.isArray(manifest.items)?manifest.items:[];
    manifest.items.push({kind:"image",status:"failed",code:"MEDIA_SNAPSHOT_INVALID"});
  }
  manifest.inputs=safeInputs;
  manifest.drawingImageSources=drawingImageSources;
  const collectible=new Set(Array.isArray(manifest.collectibleImageHashes)?manifest.collectibleImageHashes.slice(0,6):[]);
  manifest.collectibleImageHashes=safeInputs.filter(input=>collectible.has(input.sha256)).map(input=>input.sha256);
  if(fs.existsSync(target)){const stat=fs.lstatSync(target);if(!stat.isFile()||stat.isSymbolicLink())throw new Error("media_manifest_path_invalid");}
  const temp=`${target}.${process.pid}.${randomUUID()}.tmp`;
  try{fs.writeFileSync(temp,`${JSON.stringify(manifest)}\n`,{flag:"wx",mode:0o600});fs.renameSync(temp,target);}
  catch{try{fs.unlinkSync(temp)}catch{};throw new Error("media_manifest_write_failed");}
  return relative;
}
