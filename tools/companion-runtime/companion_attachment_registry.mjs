import { createHash } from "node:crypto";
import { mkdir, lstat, readFile, realpath, rename, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { readForgottenPrivateSources } from "./companion_forgotten_sources.mjs";
import { inboundManifestRelativePath } from "./companion_qq_history.mjs";

const SCHEMA = "companion-attachment-registry-v1";
const registryWrites = new Map();
const MAX_BYTES = 25 * 1024 * 1024;
const HEX_256 = /^[a-f0-9]{64}$/i;
const identity = value => (typeof value === "string" || Number.isSafeInteger(value)) ? String(value).trim() : "";
const sha256 = bytes => createHash("sha256").update(bytes).digest("hex");
const scopeShape = scope => !!scope && typeof scope === "object"
  && typeof scope.sessionId === "string" && scope.sessionId.length > 0 && scope.sessionId.length <= 256
  && ["group", "private"].includes(scope.kind)
  && identity(scope.conversationId).length > 0 && identity(scope.conversationId).length <= 128
  && identity(scope.botId).length > 0 && identity(scope.botId).length <= 128;
const sameScope = (a, b) => scopeShape(a) && scopeShape(b)
  && a.sessionId === b.sessionId && a.kind === b.kind
  && identity(a.conversationId) === identity(b.conversationId) && identity(a.botId) === identity(b.botId);
const scopeKey = scope => sha256(Buffer.from(JSON.stringify({
  sessionId: scope.sessionId, kind: scope.kind,
  conversationId: identity(scope.conversationId), botId: identity(scope.botId),
}))).slice(0, 40);
const artifactKey = (scope, messageId, segmentIndex, fileRef) => sha256(Buffer.from(JSON.stringify({
  scope: { sessionId: scope.sessionId, kind: scope.kind,
    conversationId: identity(scope.conversationId), botId: identity(scope.botId) },
  messageId, segmentIndex, fileRef: identity(fileRef),
}))).slice(0, 40);
const registryIndexPath = (root, scope) => path.join(root, "attachment-registry", "scopes", `${scopeKey(scope)}.json`);
const sourceTimeSeconds = value => Number.isSafeInteger(value) && value > 0 ? value
  : typeof value === "string" && Number.isFinite(Date.parse(value)) ? Math.floor(Date.parse(value) / 1000) : null;
const extFor = name => {
  const ext = path.extname(typeof name === "string" ? name : "").toLowerCase();
  return /^\.[a-z0-9]{1,10}$/.test(ext) ? ext : ".bin";
};
const publicEntry = (entry, root) => ({
  ...entry,
  localPath: path.join(root, ...entry.objectPath.split("/")),
});

function validEnvelope(envelope) {
  return envelope?.schema === "companion-inbound-v1" && envelope.status === "ok"
    && scopeShape(envelope.scope) && Number.isSafeInteger(envelope.messageId) && envelope.messageId !== 0
    && Array.isArray(envelope.segments);
}

async function checkedRoot(root) {
  const resolved = path.resolve(root ?? "");
  const actual = await realpath(resolved);
  if (actual !== resolved) throw new Error("registry_root_invalid");
  const st = await lstat(actual);
  if (!st.isDirectory() || st.isSymbolicLink()) throw new Error("registry_root_invalid");
  return actual;
}

function attachmentDirectory(root, envelope) {
  const manifestRelative = inboundManifestRelativePath(envelope);
  return path.dirname(path.join(root, ...manifestRelative.split("/")));
}

async function assertNoSymlinkPath(root, target, { allowMissing = false } = {}) {
  const relative = path.relative(root, target);
  if (!relative || relative === ".." || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative)) return false;
  let current = root;
  for (const [index, part] of relative.split(path.sep).entries()) {
    current = path.join(current, part);
    try {
      const st = await lstat(current);
      if (st.isSymbolicLink()) return false;
      if (index < relative.split(path.sep).length - 1 && !st.isDirectory()) return false;
    } catch (error) {
      if (allowMissing && error?.code === "ENOENT") return true;
      return false;
    }
  }
  return true;
}

async function readRegistry(indexPath) {
  try {
    const value = JSON.parse(await readFile(indexPath, "utf8"));
    if (value?.schema !== SCHEMA || !Array.isArray(value.entries)) throw new Error("registry_index_invalid");
    return value;
  } catch (error) {
    if (error?.code === "ENOENT") return { schema: SCHEMA, entries: [] };
    throw error;
  }
}

async function writeRegistry(indexPath, registry) {
  const temp = `${indexPath}.${process.pid}.${Date.now()}.tmp`;
  try {
    await writeFile(temp, `${JSON.stringify(registry)}\n`, { flag: "wx", mode: 0o600 });
    await rename(temp, indexPath);
  } catch (error) {
    await rm(temp, { force: true }).catch(() => {});
    throw error;
  }
}

function validOriginRequest({ scope, sourceMessageId, artifactId } = {}) {
  return scopeShape(scope) && Number.isSafeInteger(sourceMessageId) && sourceMessageId !== 0
    && typeof artifactId === "string" && /^[a-f0-9]{40}$/i.test(artifactId);
}

function privateForgottenMarkers(root, scope) {
  if (scope.kind !== "private") return { status: "ok", blocksQQ: () => false };
  try {
    const completeScope = { personaId: "wakaba_mutsumi", sessionId: scope.sessionId, kind: scope.kind,
      conversationId: identity(scope.conversationId), botId: identity(scope.botId) };
    const episodeScope = `private:${completeScope.sessionId}:${completeScope.conversationId}:${completeScope.botId}`;
    return { status: "ok", ...readForgottenPrivateSources(root, completeScope, episodeScope) };
  } catch { return { status: "unavailable", blocksQQ: () => false }; }
}

export function isForgottenPrivateSource(root, scope, sourceMessageId, sourceOccurredAt) {
  if (!scopeShape(scope) || !Number.isSafeInteger(sourceMessageId) || sourceMessageId === 0)
    return { status: "refused", code: "REQUEST_INVALID", blocked: false };
  if (scope.kind !== "private") return { status: "ok", blocked: false };
  const markers = privateForgottenMarkers(root, scope);
  if (markers.status !== "ok") return { status: "unavailable", code: "FORGOTTEN_SOURCE_READ_FAILED", blocked: false };
  return { status: "ok", blocked: markers.blocksQQ(sourceMessageId, sourceTimeSeconds(sourceOccurredAt)) };
}

function entryMatchesOrigin(entry, scope, sourceMessageId, artifactId) {
  return !!entry && sameScope(entry.scope, scope) && entry.sourceMessageId === sourceMessageId
    && Number.isSafeInteger(entry.segmentIndex) && entry.segmentIndex >= 0
    && artifactKey(scope, sourceMessageId, entry.segmentIndex, entry.fileRef) === artifactId;
}

async function readVerifiedObject(base, entry) {
  if (!/^attachment-registry\/objects\/[a-f0-9]{64}\.[a-z0-9]{1,10}$/i.test(entry?.objectPath ?? "")
      || !HEX_256.test(entry?.sha256 ?? "") || !Number.isSafeInteger(entry?.bytes)
      || entry.bytes < 1 || entry.bytes > MAX_BYTES) return { error: "REGISTRY_ENTRY_INVALID" };
  const file = path.join(base, ...entry.objectPath.split("/"));
  if (!await assertNoSymlinkPath(base, file)) return { error: "ORIGINAL_OBJECT_INVALID" };
  try {
    const st = await lstat(file);
    if (!st.isFile() || st.isSymbolicLink() || st.size !== entry.bytes) return { error: "ORIGINAL_HASH_MISMATCH" };
    const bytes = await readFile(file);
    if (sha256(bytes) !== entry.sha256 || path.basename(file).slice(0, 64) !== entry.sha256)
      return { error: "ORIGINAL_HASH_MISMATCH" };
    return { bytes, file };
  } catch { return { error: "ORIGINAL_OBJECT_MISSING" }; }
}

async function withRegistryLock(lockPath, action) {
  let handle;
  try {
    handle = await import("node:fs/promises").then(({ open }) => open(lockPath, "wx", 0o600));
  } catch (error) {
    if (error?.code === "EEXIST") throw new Error("registry_busy");
    throw error;
  }
  try { return await action(); }
  finally {
    try { await handle.close(); } catch { /* lock cleanup still attempted */ }
    try { await rm(lockPath, { force: true }); } catch { /* busy is safer than unsafe overwrite */ }
  }
}

async function serializeRegistryWrite(lockPath, action) {
  const previous = registryWrites.get(lockPath) ?? Promise.resolve();
  const current = previous.catch(() => {}).then(() => withRegistryLock(lockPath, action));
  registryWrites.set(lockPath, current);
  try {
    return await current;
  } finally {
    if (registryWrites.get(lockPath) === current) registryWrites.delete(lockPath);
  }
}

/**
 * Register only a file segment from an accepted normalized inbound envelope,
 * and only when the already-acquired original is present beneath that event's
 * existing inbound-media staging directory. This function performs no network
 * request and never treats message metadata as proof that bytes were saved.
 */
export async function registerReceivedAttachment({ root, envelope, segmentIndex, sourcePath, expectedSha256 } = {}) {
  if (!validEnvelope(envelope)) return { status: "refused", code: "INBOUND_EVENT_INVALID" };
  const segment = envelope.segments[segmentIndex];
  if (!Number.isSafeInteger(segmentIndex) || segmentIndex < 0 || segment?.type !== "file") {
    return { status: "refused", code: "ATTACHMENT_SEGMENT_INVALID" };
  }
  if (expectedSha256 !== undefined && (typeof expectedSha256 !== "string" || !HEX_256.test(expectedSha256))) {
    return { status: "refused", code: "EXPECTED_HASH_INVALID" };
  }
  let base;
  try { base = await checkedRoot(root); }
  catch { return { status: "refused", code: "REGISTRY_ROOT_INVALID" }; }

  const eventDir = attachmentDirectory(base, envelope);
  const supplied = path.resolve(typeof sourcePath === "string" ? sourcePath : "");
  const sourceRel = path.relative(eventDir, supplied);
  if (!sourcePath || !sourceRel || sourceRel === ".." || sourceRel.startsWith(`..${path.sep}`) || path.isAbsolute(sourceRel)) {
    return { status: "refused", code: "SOURCE_EVENT_SCOPE_MISMATCH" };
  }
  if (!await assertNoSymlinkPath(base, supplied)) {
    // Missing local bytes mean there is no saved artifact to claim.
    try { await lstat(supplied); }
    catch (error) { if (error?.code === "ENOENT") return { status: "not_saved", code: "ORIGINAL_NOT_ACQUIRED" }; }
    return { status: "refused", code: "SOURCE_PATH_INVALID" };
  }
  let sourceBytes;
  try {
    const st = await lstat(supplied);
    if (!st.isFile() || st.isSymbolicLink() || st.size < 1 || st.size > MAX_BYTES) return { status: "refused", code: "ORIGINAL_SIZE_INVALID" };
    sourceBytes = await readFile(supplied);
  } catch (error) {
    if (error?.code === "ENOENT") return { status: "not_saved", code: "ORIGINAL_NOT_ACQUIRED" };
    return { status: "refused", code: "ORIGINAL_READ_FAILED" };
  }
  const digest = sha256(sourceBytes);
  if (expectedSha256 && digest !== expectedSha256.toLowerCase()) return { status: "refused", code: "ORIGINAL_HASH_MISMATCH" };
  const forgotten = isForgottenPrivateSource(root, envelope.scope, envelope.messageId, envelope.sourceOccurredAt);
  if (forgotten.status !== "ok") return { status: "failed", code: forgotten.code };
  if (forgotten.blocked) return { status: "refused", code: "FORGOTTEN_SOURCE" };

  const archive = path.join(base, "attachment-registry", "objects");
  const indexDir = path.join(base, "attachment-registry", "scopes");
  try {
    for (const dir of [path.dirname(archive), archive, indexDir]) {
      if (!await assertNoSymlinkPath(base, dir, { allowMissing: true })) throw new Error();
      await mkdir(dir, { recursive: true, mode: 0o700 });
      if (!await assertNoSymlinkPath(base, dir) || await realpath(dir) !== dir) throw new Error();
    }
  } catch { return { status: "refused", code: "REGISTRY_PATH_INVALID" }; }

  const scope = { sessionId: envelope.scope.sessionId, kind: envelope.scope.kind,
    conversationId: identity(envelope.scope.conversationId), botId: identity(envelope.scope.botId) };
  const fileRef = identity(segment.data?.file_id ?? segment.data?.file_hash ?? segment.data?.hash ?? segment.data?.uuid ?? segment.data?.id);
  const artifactId = artifactKey(scope, envelope.messageId, segmentIndex, fileRef);
  const objectPath = `attachment-registry/objects/${digest}${extFor(segment.data?.name)}`;
  const objectFile = path.join(base, ...objectPath.split("/"));
  const indexPath = path.join(indexDir, `${scopeKey(scope)}.json`);
  const lockPath = `${indexPath}.lock`;

  try {
    return await serializeRegistryWrite(lockPath, async () => {
      const registry = await readRegistry(indexPath);
      const prior = registry.entries.find(entry => entry.artifactId === artifactId);
      if (prior) {
        if (prior.sha256 !== digest) return { status: "refused", code: "ARTIFACT_HASH_CHANGED" };
        if (prior.useState === "stopped") return { status: "refused", code: "ARTIFACT_STOPPED" };
        const objectStat = await lstat(objectFile).catch(() => null);
        if (!objectStat?.isFile() || objectStat.isSymbolicLink()) return { status: "refused", code: "ORIGINAL_OBJECT_MISSING" };
        const saved = await readFile(objectFile);
        if (saved.length !== prior.bytes || sha256(saved) !== prior.sha256) return { status: "refused", code: "ORIGINAL_HASH_MISMATCH" };
        return { status: "saved", deduplicated: true, artifact: publicEntry(prior, base) };
      }

      try { await writeFile(objectFile, sourceBytes, { flag: "wx", mode: 0o600 }); }
      catch (error) {
        if (error?.code !== "EEXIST") throw error;
        const objectStat = await lstat(objectFile);
        if (!objectStat.isFile() || objectStat.isSymbolicLink()) return { status: "refused", code: "ORIGINAL_OBJECT_INVALID" };
        const saved = await readFile(objectFile);
        if (saved.length !== sourceBytes.length || sha256(saved) !== digest) return { status: "refused", code: "ORIGINAL_HASH_MISMATCH" };
      }
      const entry = {
        artifactId, sourceMessageId: envelope.messageId, segmentIndex,
        fileRef: fileRef || null, fileName: String(segment.data?.name || "attachment").slice(0, 255),
        mediaType: typeof segment.data?.type === "string" ? segment.data.type.slice(0, 80) : null,
        sha256: digest, bytes: sourceBytes.length, scope, objectPath,
        ...(sourceTimeSeconds(envelope.sourceOccurredAt) !== null ? { sourceOccurredAt: sourceTimeSeconds(envelope.sourceOccurredAt) } : {}),
        savedAt: new Date().toISOString(), saveState: "saved", useState: "active",
      };
      registry.entries.push(entry);
      // The object is content-addressed and harmless without an index entry;
      // never report a saved artifact until its scoped record is durable.
      await writeRegistry(indexPath, registry);
      return { status: "saved", deduplicated: false, artifact: publicEntry(entry, base) };
    });
  } catch (error) {
    return { status: "failed", code: error?.message === "registry_busy" ? "REGISTRY_BUSY" : "REGISTRY_WRITE_FAILED" };
  }
}

/** Search one exact QQ session/conversation/bot scope; stopped origins are hidden. */
export async function findReceivedAttachments({ root, scope, query = {}, limit = 20 } = {}) {
  if (!scopeShape(scope)) return { status: "refused", code: "SCOPE_INVALID", artifacts: [] };
  let base;
  try { base = await checkedRoot(root); }
  catch { return { status: "refused", code: "REGISTRY_ROOT_INVALID", artifacts: [] }; }
  const indexPath = registryIndexPath(base, scope);
  try { await lstat(indexPath); }
  catch (error) {
    if (error?.code === "ENOENT") return { status: "unavailable", code: "REGISTRY_NOT_FOUND", artifacts: [] };
    return { status: "failed", code: "REGISTRY_READ_FAILED", artifacts: [] };
  }
  if (!await assertNoSymlinkPath(base, indexPath)) return { status: "unavailable", code: "REGISTRY_NOT_FOUND", artifacts: [] };
  let registry;
  try { registry = await readRegistry(indexPath); }
  catch { return { status: "failed", code: "REGISTRY_READ_FAILED", artifacts: [] }; }
  const markers = privateForgottenMarkers(base, scope);
  if (markers.status !== "ok") return { status: "failed", code: "FORGOTTEN_SOURCE_READ_FAILED", artifacts: [] };
  const term = typeof query.nameContains === "string" ? query.nameContains.trim().toLocaleLowerCase() : "";
  const wantedId = typeof query.artifactId === "string" ? query.artifactId : "";
  const wantedMessage = Number.isSafeInteger(query.sourceMessageId) ? query.sourceMessageId : null;
  const matches = registry.entries.filter(entry => sameScope(entry.scope, scope) && entry.useState !== "stopped"
    && !markers.blocksQQ(entry.sourceMessageId, sourceTimeSeconds(entry.sourceOccurredAt))
    && (!wantedId || entry.artifactId === wantedId)
    && (wantedMessage === null || entry.sourceMessageId === wantedMessage)
    && (!term || entry.fileName.toLocaleLowerCase().includes(term)))
    .sort((a, b) => String(b.savedAt).localeCompare(String(a.savedAt)));
  const artifacts = [];
  const bound = Number.isSafeInteger(limit) && limit > 0 ? Math.min(limit, 20) : 20;
  for (const entry of matches.slice(0, bound)) {
    const verified = await readVerifiedObject(base, entry);
    if (verified.error) return { status: "failed", code: verified.error, artifacts: [] };
    artifacts.push(publicEntry(entry, base));
  }
  return { status: "ok", artifacts };
}

/** Stop use by exact scope and original receive origin while retaining the archived bytes. */
export async function stopUsingReceivedAttachment({ root, scope, sourceMessageId, artifactId, requestId } = {}) {
  if (!validOriginRequest({ scope, sourceMessageId, artifactId })
      || typeof requestId !== "string" || !/^[A-Za-z0-9_-]{16,80}$/.test(requestId))
    return { status: "refused", code: "REQUEST_INVALID" };
  let base;
  try { base = await checkedRoot(root); }
  catch { return { status: "refused", code: "REGISTRY_ROOT_INVALID" }; }
  const indexPath = registryIndexPath(base, scope);
  try { await lstat(indexPath); }
  catch (error) {
    if (error?.code === "ENOENT") return { status: "unavailable", code: "REGISTRY_NOT_FOUND" };
    return { status: "failed", code: "REGISTRY_READ_FAILED" };
  }
  if (!await assertNoSymlinkPath(base, indexPath)) return { status: "unavailable", code: "REGISTRY_NOT_FOUND" };
  try {
    return await serializeRegistryWrite(`${indexPath}.lock`, async () => {
      const registry = await readRegistry(indexPath);
      const entry = registry.entries.find(row => row.artifactId === artifactId);
      if (!entry) return { status: "unavailable", code: "ARTIFACT_NOT_FOUND" };
      if (!entryMatchesOrigin(entry, scope, sourceMessageId, artifactId))
        return { status: "refused", code: "SOURCE_ARTIFACT_MISMATCH" };
      const verified = await readVerifiedObject(base, entry);
      if (verified.error) return { status: "failed", code: verified.error };
      if (entry.useState === "stopped")
        return { status: "stopped", idempotent: true, artifactId, sourceMessageId,
          stoppedAt: entry.stoppedAt, originalRetained: true };
      entry.useState = "stopped";
      entry.stoppedAt = new Date().toISOString();
      entry.stopRequestId = requestId;
      await writeRegistry(indexPath, registry);
      return { status: "stopped", idempotent: false, artifactId, sourceMessageId,
        stoppedAt: entry.stoppedAt, sha256: entry.sha256, bytes: entry.bytes, originalRetained: true };
    });
  } catch (error) {
    return { status: "failed", code: error?.message === "registry_busy" ? "REGISTRY_BUSY" : "REGISTRY_WRITE_FAILED" };
  }
}

/** Open only an active artifact at its exact scope and original receive event. */
export async function openReceivedAttachment({ root, scope, sourceMessageId, artifactId } = {}) {
  if (!validOriginRequest({ scope, sourceMessageId, artifactId }))
    return { status: "refused", code: "REQUEST_INVALID" };
  let base;
  try { base = await checkedRoot(root); }
  catch { return { status: "refused", code: "REGISTRY_ROOT_INVALID" }; }
  const indexPath = registryIndexPath(base, scope);
  if (!await assertNoSymlinkPath(base, indexPath)) return { status: "unavailable", code: "REGISTRY_NOT_FOUND" };
  let registry;
  try { registry = await readRegistry(indexPath); }
  catch (error) {
    return error?.code === "ENOENT" ? { status: "unavailable", code: "REGISTRY_NOT_FOUND" }
      : { status: "failed", code: "REGISTRY_READ_FAILED" };
  }
  const entry = registry.entries.find(row => row.artifactId === artifactId);
  if (!entry) return { status: "unavailable", code: "ARTIFACT_NOT_FOUND" };
  if (!entryMatchesOrigin(entry, scope, sourceMessageId, artifactId))
    return { status: "refused", code: "SOURCE_ARTIFACT_MISMATCH" };
  const forgotten = isForgottenPrivateSource(base, scope, sourceMessageId, entry.sourceOccurredAt);
  if (forgotten.status !== "ok") return { status: "unavailable", code: forgotten.code };
  if (forgotten.blocked) return { status: "refused", code: "FORGOTTEN_SOURCE" };
  if (entry.useState === "stopped") return { status: "refused", code: "ARTIFACT_STOPPED" };
  const verified = await readVerifiedObject(base, entry);
  if (verified.error) return { status: "failed", code: verified.error };
  return { status: "ok", artifact: {
    artifactId: entry.artifactId, sourceMessageId: entry.sourceMessageId,
    fileName: entry.fileName, mediaType: entry.mediaType, sha256: entry.sha256, bytes: entry.bytes,
  }, data: verified.bytes };
}

/** Check suppression before an inbound duplicate of the same attachment is reacquired or extracted. */
export async function getReceivedAttachmentUseState({ root, scope, sourceMessageId, sourceOccurredAt, segmentIndex, fileRef } = {}) {
  if (!scopeShape(scope) || !Number.isSafeInteger(sourceMessageId) || sourceMessageId === 0
      || !Number.isSafeInteger(segmentIndex) || segmentIndex < 0
      || fileRef !== undefined && !(typeof fileRef === "string" || Number.isSafeInteger(fileRef)))
    return { status: "refused", code: "REQUEST_INVALID" };
  let base;
  try { base = await checkedRoot(root); }
  catch { return { status: "refused", code: "REGISTRY_ROOT_INVALID" }; }
  const forgotten = isForgottenPrivateSource(base, scope, sourceMessageId, sourceOccurredAt);
  if (forgotten.status !== "ok") return { status: "failed", code: forgotten.code };
  if (forgotten.blocked) return { status: "stopped", code: "FORGOTTEN_SOURCE" };
  const normalizedRef = identity(fileRef);
  const artifactId = artifactKey(scope, sourceMessageId, segmentIndex, normalizedRef);
  const indexPath = registryIndexPath(base, scope);
  try {
    if (!await assertNoSymlinkPath(base, indexPath, { allowMissing: true }))
      return { status: "failed", code: "REGISTRY_PATH_INVALID" };
    try { await lstat(indexPath); }
    catch (error) {
      if (error?.code === "ENOENT") return { status: "active", artifactId };
      return { status: "failed", code: "REGISTRY_READ_FAILED" };
    }
    if (!await assertNoSymlinkPath(base, indexPath)) return { status: "failed", code: "REGISTRY_PATH_INVALID" };
    const registry = await readRegistry(indexPath);
    const entry = registry.entries.find(row => row.artifactId === artifactId);
    if (!entry) return { status: "active", artifactId };
    if (!entryMatchesOrigin(entry, scope, sourceMessageId, artifactId))
      return { status: "failed", code: "SOURCE_ARTIFACT_MISMATCH" };
    return { status: entry.useState === "stopped" ? "stopped" : "active", artifactId };
  } catch (error) {
    if (error?.code === "ENOENT") return { status: "active", artifactId };
    return { status: "failed", code: "REGISTRY_READ_FAILED" };
  }
}

export async function findAttachmentsForRole(root, scope, query) {
  const result = await findReceivedAttachments({ root, scope, limit: 3,
    query: { nameContains: typeof query === "string" ? query : "" } });
  return {
    status: result.status,
    ...(result.code ? { code: result.code } : {}),
    artifacts: result.artifacts.map(row => ({
      id: row.artifactId,
      name: row.fileName,
      bytes: row.bytes,
      saved_at: row.savedAt,
      source_message_id: row.sourceMessageId,
    })),
  };
}

export const companionAttachmentRegistryLimits = Object.freeze({ maxBytes: MAX_BYTES, maxResults: 20 });
