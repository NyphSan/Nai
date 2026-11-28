import fs from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { inboundManifestRelativePath } from './companion_qq_history.mjs';

const SCOPE_KEYS = ['sessionId', 'kind', 'conversationId', 'botId'];
const HASH = /^[a-f0-9]{64}$/;
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;
const MAX_GENERATED_IMAGE_BYTES = 25 * 1024 * 1024;
export const MAX_DRAWING_REFERENCES = 3;
export const MAX_GENERATED_DRAWING_CANDIDATES = 20;

function sameScope(a, b) {
  return !!a && !!b && SCOPE_KEYS.every(key => a[key] === b[key]);
}

function readLocalFile(root, relative, limit) {
  const file = path.resolve(root, ...relative.split('/'));
  const stat = fs.lstatSync(file);
  if (!stat.isFile() || stat.isSymbolicLink() || stat.size > limit || fs.realpathSync(file) !== file) throw Error('reference_unavailable');
  return fs.readFileSync(file);
}

function readManifest(root, scope, relative) {
  if (!/^staging\/inbound-media\/[a-f0-9]{40}\/manifest\.json$/.test(relative ?? '')) return null;
  const manifest = JSON.parse(readLocalFile(root, relative, 65536));
  if (manifest?.schema !== 'companion-input-media-v1' || !SCOPE_KEYS.every(key => manifest.scope?.[key] === scope[key])
      || inboundManifestRelativePath({ schema:'companion-inbound-v1', scope, messageId:manifest.messageId }) !== relative) return null;
  return manifest;
}

function descriptors(manifest, manifestFile) {
  return (Array.isArray(manifest.inputs) ? manifest.inputs.slice(0, 6) : []).flatMap((input, index) => {
    if (input?.type !== 'localImage' || !HASH.test(input.sha256 ?? '') || !Number.isSafeInteger(input.bytes)
        || input.bytes < 1 || input.bytes > MAX_IMAGE_BYTES) return [];
    const origin = Array.isArray(manifest.drawingImageSources) ? manifest.drawingImageSources[index]
      : (Array.isArray(manifest.collectibleImageHashes) && manifest.collectibleImageHashes.includes(input.sha256) ? 'attachment' : null);
    if (origin !== 'attachment' && origin !== 'quote') return [];
    const stem = path.posix.join(path.posix.dirname(manifestFile), `native-${input.sha256}`);
    const ext = input.path === `${stem}.png` ? 'png' : input.path === `${stem}.jpg` ? 'jpg' : null;
    if (!ext) return [];
    return [{ manifestFile, messageId:manifest.messageId, index, sha256:input.sha256, bytes:input.bytes, origin, ext }];
  });
}

export function bindDrawingReferences(root, scope, mediaFile, contextMediaFiles = [], currentMessageId = null, options = {}) {
  const sources = [...new Set([mediaFile, ...contextMediaFiles.slice(0, 2)].filter(Boolean))];
  const images = new Map();
  for (const manifestFile of sources) {
    try {
      const manifest = readManifest(root, scope, manifestFile);
      if (!manifest) continue;
      if (manifestFile === mediaFile && currentMessageId !== null && manifest.messageId !== currentMessageId) continue;
      for (const item of descriptors(manifest, manifestFile)) images.set(`ref-${images.size + 1}`, item);
    } catch {}
  }
  const generatedCandidates = Array.isArray(options?.generatedCandidates)
    ? options.generatedCandidates.slice(0, MAX_GENERATED_DRAWING_CANDIDATES) : [];
  for (const candidate of generatedCandidates) {
    const taskId = candidate?.taskId;
    const ext = candidate?.mediaType === 'image/png' ? 'png' : candidate?.mediaType === 'image/jpeg'
      ? path.posix.extname(candidate.relativePath ?? '').slice(1) : null;
    const expectedRelativePath = typeof taskId === 'string' && /^[A-Za-z0-9_-]{1,200}$/.test(taskId)
      && ['png', 'jpg', 'jpeg'].includes(ext)
      ? path.posix.join('image-artifacts', taskId, `artifact.${ext}`) : null;
    if (!expectedRelativePath || candidate.relativePath !== expectedRelativePath || !sameScope(candidate.scope, scope)
        || !HASH.test(candidate.sha256 ?? '') || !Number.isSafeInteger(candidate.bytes)
        || candidate.bytes < 1 || candidate.bytes > MAX_GENERATED_IMAGE_BYTES
        || typeof candidate.taskRef !== 'string' || !candidate.taskRef.trim()
        || typeof candidate.senderId !== 'string' || !candidate.senderId.trim()
        || !['string','number'].includes(typeof candidate.sourceMessageId)
        || candidate.mediaType !== (ext === 'png' ? 'image/png' : 'image/jpeg')) continue;
    images.set(`ref-${images.size + 1}`, {
      kind: 'generated', sourceTaskId: taskId, sourceTaskRef: candidate.taskRef,
      sourceSenderId: candidate.senderId, sourceMessageId:String(candidate.sourceMessageId),
      sourceScope: structuredClone(candidate.scope), relativePath: expectedRelativePath,
      sha256: candidate.sha256, bytes: candidate.bytes, ext, mediaType: candidate.mediaType,
      ...(typeof candidate.createdAt === 'string' ? { createdAt:candidate.createdAt } : {}),
    });
  }
  return {
    choices: [...images].map(([image_ref, item]) => ({
      image_ref,
      ...(item.kind === 'generated' ? {
        source:'generated', source_task_id:item.sourceTaskId, source_task_ref:item.sourceTaskRef,
        source_sender_id:item.sourceSenderId, source_message_id:item.sourceMessageId,
        source_scope:structuredClone(item.sourceScope), sha256:item.sha256, media_type:item.mediaType,
        ...(item.createdAt ? { created_at:item.createdAt } : {}),
      } : {
        message_id:String(item.messageId), image_number:item.index + 1,
        source:item.manifestFile === mediaFile ? item.origin : `earlier_${item.origin}`,
      }),
    })),
    resolve(refs) {
      if (!Array.isArray(refs) || refs.length < 1 || refs.length > MAX_DRAWING_REFERENCES || new Set(refs).size !== refs.length
          || refs.some(ref => !images.has(ref))) return null;
      return refs.map(ref => images.get(ref));
    },
  };
}

// Explicit requests never change intent because a reference is absent. The
// no-intent mapping is kept only for calls created before intent was added.
export function resolveDrawingIntent(binding, { intent, referenceImages } = {}) {
  const legacy = intent === undefined;
  const refsProvided = referenceImages !== undefined;
  const refs = referenceImages;
  const resolvedIntent = legacy ? (refs === undefined ? 'new' : Array.isArray(refs) && refs.length > 0 ? 'edit' : null) : intent;
  const intentSource = legacy ? 'compat' : 'explicit';
  if (!['new', 'edit', 'redraw'].includes(resolvedIntent)) {
    return { status:'refused', reason:legacy ? 'drawing_reference_missing' : 'drawing_intent_invalid' };
  }
  if (resolvedIntent === 'new') {
    if (refsProvided && (!Array.isArray(refs) || refs.length > 0)) {
      return { status:'refused', reason:'drawing_reference_unexpected' };
    }
    return { status:'bound', intent:resolvedIntent, intentSource, references:[], referenceMetadata:[] };
  }
  if (!Array.isArray(refs) || refs.length === 0) {
    const count = Array.isArray(binding?.choices) ? binding.choices.length : 0;
    return { status:'refused', reason:count > 1 ? 'drawing_reference_ambiguous' : 'drawing_reference_missing' };
  }
  const references = binding?.resolve?.(refs);
  if (!references) return { status:'refused', reason:'drawing_reference_unavailable' };
  const choiceByRef = new Map((binding.choices ?? []).map(choice => [choice.image_ref, choice]));
  const referenceMetadata = refs.map((ref, index) => {
    const choice = choiceByRef.get(ref);
    const reference = references[index];
    return reference?.kind === 'generated'
      ? { image_ref:ref, source:'generated', source_task_id:reference.sourceTaskId,
          source_task_ref:reference.sourceTaskRef, source_sender_id:reference.sourceSenderId,
          source_message_id:reference.sourceMessageId, source_scope:structuredClone(reference.sourceScope),
          sha256:reference.sha256, media_type:reference.mediaType,
          ...(reference.createdAt ? { created_at:reference.createdAt } : {}) }
      : { image_ref:ref, source:choice?.source ?? 'unknown', message_id:String(reference.messageId),
          image_number:reference.index + 1, sha256:reference.sha256 };
  });
  return { status:'bound', intent:resolvedIntent, intentSource, references, referenceMetadata };
}

// Read and hash before copying into this task's own isolated working directory.
export function readDrawingReferences(root, scope, references) {
  if (!Array.isArray(references) || references.length < 1 || references.length > MAX_DRAWING_REFERENCES) throw Error('reference_unavailable');
  return references.map(ref => {
    if (ref?.kind === 'generated') {
      const stateName = scope?.kind === 'private' ? 'qq-worker-state' : scope?.kind === 'group' ? 'qq-group-worker-state' : null;
      const expectedRelativePath = typeof ref.sourceTaskId === 'string'
        && /^[A-Za-z0-9_-]{1,200}$/.test(ref.sourceTaskId)
        && ['png', 'jpg', 'jpeg'].includes(ref.ext)
        ? path.posix.join('image-artifacts', ref.sourceTaskId, `artifact.${ref.ext}`) : null;
      if (!stateName || !expectedRelativePath || ref.relativePath !== expectedRelativePath
          || !sameScope(ref.sourceScope, scope) || !HASH.test(ref.sha256 ?? '')
          || !Number.isSafeInteger(ref.bytes) || ref.bytes < 1 || ref.bytes > MAX_GENERATED_IMAGE_BYTES
          || typeof ref.sourceTaskRef !== 'string' || !ref.sourceTaskRef.trim()
          || typeof ref.sourceSenderId !== 'string' || !ref.sourceSenderId.trim()
          || typeof ref.sourceMessageId !== 'string' || !ref.sourceMessageId
          || ref.mediaType !== (ref.ext === 'png' ? 'image/png' : 'image/jpeg')) throw Error('reference_unavailable');
      const file = path.join(root, stateName, ...expectedRelativePath.split('/'));
      const bytes = readLocalFile(root, path.relative(root, file).split(path.sep).join('/'), MAX_GENERATED_IMAGE_BYTES);
      if (bytes.length !== ref.bytes || createHash('sha256').update(bytes).digest('hex') !== ref.sha256) throw Error('reference_unavailable');
      const signature = bytes.length >= 8 && bytes.subarray(0, 8).equals(Buffer.from([137,80,78,71,13,10,26,10])) ? 'image/png'
        : bytes.length >= 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff ? 'image/jpeg' : null;
      if (signature !== ref.mediaType || (signature === 'image/png' && ref.ext !== 'png')
          || (signature === 'image/jpeg' && !['jpg', 'jpeg'].includes(ref.ext))) throw Error('reference_unavailable');
      return { bytes, ext:ref.ext };
    }
    const manifest = readManifest(root, scope, ref?.manifestFile);
    const item = manifest && descriptors(manifest, ref.manifestFile).find(row => row.index === ref.index);
    if (!item || !Object.keys(item).every(key => item[key] === ref[key])) throw Error('reference_unavailable');
    const file = path.posix.join(path.posix.dirname(item.manifestFile), `native-${item.sha256}.${item.ext}`);
    const bytes = readLocalFile(root, file, MAX_IMAGE_BYTES);
    if (bytes.length !== item.bytes || createHash('sha256').update(bytes).digest('hex') !== item.sha256) throw Error('reference_unavailable');
    return { bytes, ext:item.ext };
  });
}
