import {createHash} from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const ID = /^[a-z0-9_-]{1,40}$/;
const FILE = /^[a-z0-9_-]{1,40}\.(?:png|gif|jpe?g)$/i;
const HASH = /^[a-f0-9]{64}$/;
const MAX_BYTES = 4 * 1024 * 1024;
const MAX_CATALOG_BYTES = 32768;
const MAX_CATALOG_ENTRIES = 32;
const LOCK_WAIT_MS = 5000;

function regularFile(file, limit) {
  const stat = fs.lstatSync(file);
  return stat.isFile() && stat.size > 0 && stat.size <= limit;
}

function verifiedStickerAsset({filePath,sha256}) {
  try {
    if (!regularFile(filePath, MAX_BYTES)) return false;
    const bytes = fs.readFileSync(filePath);
    if (createHash('sha256').update(bytes).digest('hex') !== sha256) return false;
    return bytes.subarray(0, 8).equals(Buffer.from('89504e470d0a1a0a', 'hex'))
      || /^GIF8[79]a$/.test(bytes.toString('ascii', 0, 6))
      || bytes.subarray(0, 3).equals(Buffer.from('ffd8ff', 'hex'));
  } catch {
    return false;
  }
}

function imageType(bytes) {
  if (bytes.subarray(0, 8).equals(Buffer.from('89504e470d0a1a0a', 'hex'))) return 'png';
  if (/^GIF8[79]a$/.test(bytes.toString('ascii', 0, 6))) return 'gif';
  if (bytes.subarray(0, 3).equals(Buffer.from('ffd8ff', 'hex'))) return 'jpg';
  return null;
}

function safeRoot(root) {
  const absolute = path.resolve(root);
  const real = fs.realpathSync(absolute);
  if (absolute !== real || !fs.lstatSync(absolute).isDirectory()) throw new Error('sticker_root_invalid');
  return real;
}

function safeDirectory(parent, name, {create = false} = {}) {
  const directory = path.join(parent, name);
  try {
    if (create) fs.mkdirSync(directory, {recursive:true});
    const stat = fs.lstatSync(directory);
    if (!stat.isDirectory() || stat.isSymbolicLink() || fs.realpathSync(directory) !== directory) {
      throw new Error('sticker_path_invalid');
    }
    return directory;
  } catch (error) {
    if (error?.code === 'ENOENT') return null;
    throw error;
  }
}

function verifiedInboundSource(root, sourcePath, sha256) {
  if (typeof sourcePath !== 'string' || !path.isAbsolute(sourcePath) || !HASH.test(sha256 ?? '')) {
    throw new Error('sticker_source_invalid');
  }
  const resolvedRoot = safeRoot(root);
  const staging = safeDirectory(resolvedRoot, 'staging');
  if (!staging) throw new Error('sticker_source_invalid');
  const inbound = safeDirectory(staging, 'inbound-media');
  if (!inbound) throw new Error('sticker_source_invalid');
  const absolute = path.resolve(sourcePath);
  const relative = path.relative(inbound, absolute);
  const parts = relative.split(path.sep);
  if (path.isAbsolute(relative) || parts.length !== 2 || !/^[a-f0-9]{40}$/.test(parts[0])
      || !new RegExp(`^native-${sha256}\\.(?:png|jpg)$`, 'i').test(parts[1])) {
    throw new Error('sticker_source_scope_invalid');
  }
  const scoped = safeDirectory(inbound, parts[0]);
  if (!scoped) throw new Error('sticker_source_invalid');
  const file = path.join(scoped, parts[1]);
  const stat = fs.lstatSync(file);
  if (!stat.isFile() || stat.isSymbolicLink() || fs.realpathSync(file) !== file
      || fs.realpathSync(path.dirname(file)) !== scoped) throw new Error('sticker_source_path_invalid');
  const bytes = fs.readFileSync(file);
  const after = fs.lstatSync(file);
  if (after.dev !== stat.dev || after.ino !== stat.ino || after.size !== stat.size
      || after.mtimeMs !== stat.mtimeMs || bytes.length !== stat.size
      || bytes.length === 0 || bytes.length > MAX_BYTES) throw new Error('sticker_source_changed');
  const actualHash = createHash('sha256').update(bytes).digest('hex');
  const type = imageType(bytes);
  if (actualHash !== sha256 || !type || (type === 'jpg' && !parts[1].toLowerCase().endsWith('.jpg'))
      || (type !== 'jpg' && !parts[1].toLowerCase().endsWith(`.${type}`))) {
    throw new Error('sticker_source_verification_failed');
  }
  return {resolvedRoot, bytes, type};
}

function lockIsStale(lockPath) {
  try {
    const owner = JSON.parse(fs.readFileSync(path.join(lockPath, 'owner.json'), 'utf8'));
    if (Number.isSafeInteger(owner.pid) && owner.pid > 0) {
      try { process.kill(owner.pid, 0); return false; }
      catch (error) { if (error?.code === 'EPERM') return false; if (error?.code === 'ESRCH') return true; }
    }
    return Date.now() - fs.statSync(lockPath).mtimeMs > 10000;
  } catch {
    try { return Date.now() - fs.statSync(lockPath).mtimeMs > 10000; }
    catch { return false; }
  }
}

function acquireCatalogLock(directory) {
  const lockPath = path.join(directory, '.catalog.lock');
  const started = Date.now();
  while (Date.now() - started < LOCK_WAIT_MS) {
    try {
      fs.mkdirSync(lockPath);
      fs.writeFileSync(path.join(lockPath, 'owner.json'), JSON.stringify({pid:process.pid, at:Date.now()}), {flag:'wx'});
      return () => fs.rmSync(lockPath, {recursive:true, force:true});
    } catch (error) {
      if (error?.code !== 'EEXIST') {
        try { fs.rmSync(lockPath, {recursive:true, force:true}); } catch {}
        throw error;
      }
      if (lockIsStale(lockPath)) {
        const stalePath = `${lockPath}.stale-${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}`;
        try { fs.renameSync(lockPath, stalePath); fs.rmSync(stalePath, {recursive:true, force:true}); }
        catch {}
      }
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 10);
    }
  }
  throw new Error('sticker_catalog_busy');
}

function readStickerCatalog(directory) {
  const file = path.join(directory, 'catalog.json');
  try {
    const stat = fs.lstatSync(file);
    if (!stat.isFile() || stat.isSymbolicLink() || stat.size > MAX_CATALOG_BYTES || fs.realpathSync(file) !== file) {
      throw new Error('sticker_catalog_invalid');
    }
    const entries = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (!Array.isArray(entries)) throw new Error('sticker_catalog_invalid');
    return entries;
  } catch (error) {
    if (error?.code === 'ENOENT') return [];
    throw error;
  }
}

function atomicWriteCatalog(directory, entries) {
  const catalogPath = path.join(directory, 'catalog.json');
  const temporary = path.join(directory, `.catalog-${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}.tmp`);
  const bytes = Buffer.from(JSON.stringify(entries), 'utf8');
  if (bytes.length > MAX_CATALOG_BYTES) throw new Error('sticker_catalog_limit');
  const fd = fs.openSync(temporary, 'wx', 0o600);
  try { fs.writeFileSync(fd, bytes); fs.fsyncSync(fd); }
  finally { fs.closeSync(fd); }
  try { fs.renameSync(temporary, catalogPath); }
  catch (error) { try { fs.unlinkSync(temporary); } catch {} throw error; }
}

/** Store a verified, session-scoped sticker. Returns metadata only; never a path. */
export function collectSticker(root, sessionId, {sourcePath,sha256,label,reason} = {}) {
  if (typeof sessionId !== 'string' || !sessionId.trim() || sessionId.length > 256
      || typeof label !== 'string' || !label.trim() || label.trim().length > 60
      || typeof reason !== 'string' || !reason.trim() || reason.trim().length > 240) {
    throw new Error('sticker_metadata_invalid');
  }
  const source = verifiedInboundSource(root, sourcePath, sha256);
  const stickerDir = safeDirectory(source.resolvedRoot, 'qq-stickers', {create:true});
  const release = acquireCatalogLock(stickerDir);
  try {
    const entries = readStickerCatalog(stickerDir);
    const existing = entries.find(entry => entry?.sessionId === sessionId && entry?.sha256 === sha256);
    if (existing && ID.test(existing.id ?? '') && FILE.test(existing.file ?? '')) {
      if (!verifiedStickerAsset({filePath:path.join(stickerDir,existing.file),sha256})) throw new Error('sticker_asset_unavailable');
      return {status:'duplicate', id:existing.id, label:existing.label};
    }
    if (entries.length >= MAX_CATALOG_ENTRIES) throw new Error('sticker_catalog_limit');

    const id = createHash('sha256').update(`${sessionId}\0${sha256}`).digest('hex').slice(0, 24);
    const extension = source.type === 'jpeg' ? 'jpg' : source.type;
    const file = `s-${id}.${extension}`;
    const assetPath = path.join(stickerDir, file);
    const temporaryAsset = path.join(stickerDir, `.asset-${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}.tmp`);
    const fd = fs.openSync(temporaryAsset, 'wx', 0o600);
    try { fs.writeFileSync(fd, source.bytes); fs.fsyncSync(fd); }
    finally { fs.closeSync(fd); }
    try { fs.linkSync(temporaryAsset, assetPath); }
    catch (error) {
      if (error?.code !== 'EEXIST') { try { fs.unlinkSync(temporaryAsset); } catch {} throw error; }
      if (!verifiedStickerAsset({filePath:assetPath,sha256})) throw new Error('sticker_asset_collision');
    } finally { try { fs.unlinkSync(temporaryAsset); } catch {} }

    const entry = {id,label:label.trim(),file,sha256,sessionId,reason:reason.trim(),collectedAt:new Date().toISOString()};
    atomicWriteCatalog(stickerDir, [entry, ...entries.filter(item => !(item?.sessionId === sessionId && item?.sha256 === sha256))]);
    return {status:'stored', id, label:entry.label};
  } finally { release(); }
}

// Each session explicitly lists the assets it can use. Model output never supplies a path.
export function stickerCatalog(root, sessionId) {
  try {
    const directory = path.join(root, 'qq-stickers');
    if (!fs.lstatSync(directory).isDirectory() || fs.realpathSync(directory) !== path.join(fs.realpathSync(root), 'qq-stickers')) return [];
    const catalog = path.join(directory, 'catalog.json');
    if (!regularFile(catalog, MAX_CATALOG_BYTES)) return [];
    const entries = JSON.parse(fs.readFileSync(catalog, 'utf8'));
    if (!Array.isArray(entries)) return [];
    return entries.slice(0, 32).filter(entry => entry && entry.sessionId === sessionId
      && ID.test(entry.id ?? '') && FILE.test(entry.file ?? '') && HASH.test(entry.sha256 ?? '')
      && typeof entry.label === 'string' && entry.label.length > 0 && entry.label.length <= 60)
      .map(entry => ({...entry, filePath:path.join(directory, entry.file)}));
  } catch {
    return [];
  }
}

export function stickerChoices(root, sessionId) {
  return stickerCatalog(root, sessionId).map(({id,label}) => ({id,label}));
}

// The expression layer asks for a small, intent-matched list only when it needs a sticker.
// Keep asset paths and bytes inside this module; candidates must already be sendable.
export function searchStickerChoices(root, sessionId, query) {
  if (typeof query !== 'string' || !query.trim()) return [];
  const intent = query.trim().toLocaleLowerCase();
  const entries = stickerCatalog(root, sessionId);
  const idCounts = new Map();
  for (const entry of entries) idCounts.set(entry.id, (idCounts.get(entry.id) ?? 0) + 1);

  const matches = [];
  for (const entry of entries) {
    if (idCounts.get(entry.id) !== 1) continue;
    const {id,label} = entry;
    const idText = id.toLocaleLowerCase();
    const labelText = label.toLocaleLowerCase();
    let score = 0;
    if (idText === intent || labelText === intent) score = 100;
    else if (idText.includes(intent) || labelText.includes(intent)) score = 80;
    else {
      const terms = intent.split(/[^\p{L}\p{N}_-]+/u).filter(Boolean);
      const matchedTerms = terms.filter(term => idText.includes(term) || labelText.includes(term)).length;
      if (matchedTerms) score = 40 + matchedTerms / terms.length;
    }
    if (score > 0) matches.push({entry,score});
  }

  return matches.sort((a,b) => b.score - a.score || a.entry.id.localeCompare(b.entry.id))
    .slice(0, 5).filter(({entry}) => verifiedStickerAsset(entry))
    .map(({entry}) => ({id:entry.id,label:entry.label}));
}

export function resolveSticker(root, sessionId, message) {
  if (typeof message !== 'string' || !message.trimStart().startsWith('[[STICKER:')) return undefined;
  const id = /^\[\[STICKER:([a-z0-9_-]{1,40})\]\]$/.exec(message.trim())?.[1];
  if (!id) return null;
  const matches = stickerCatalog(root, sessionId).filter(entry => entry.id === id);
  if (matches.length !== 1) return null;
  const {filePath,sha256} = matches[0];
  return verifiedStickerAsset(matches[0]) ? {filePath,sha256} : null;
}
