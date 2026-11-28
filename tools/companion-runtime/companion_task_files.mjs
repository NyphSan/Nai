// Read-only image access over the existing scope-bound DeferredTaskStore.
import { createHash } from 'node:crypto';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const SHA = /^[a-f0-9]{64}$/;
const TASK = /^[A-Za-z0-9._:-]{1,200}$/;
const PYTHON = 'C:/Users/LocalUser/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe';
const PREVIEW_SCRIPT = fileURLToPath(new URL('./companion_task_preview_image.py', import.meta.url));
const MAX_PREVIEW_BYTES = 3 * 1024 * 1024;
const digest = data => createHash('sha256').update(data).digest('hex');

function fail(code) { return { status: 'unavailable', code }; }
function derivePreview(data) {
  return new Promise(resolve => {
    let child;
    try { child = spawn(PYTHON, ['-B', PREVIEW_SCRIPT], {stdio:['pipe','pipe','ignore'],windowsHide:true}); }
    catch { return resolve(null); }
    const chunks=[]; let size=0, settled=false;
    const finish=value=>{if(settled)return;settled=true;clearTimeout(timer);resolve(value);};
    const timer=setTimeout(()=>{child.kill();finish(null);},8000);
    child.on('error',()=>finish(null)); child.stdin.on('error',()=>{});
    child.stdout.on('data',chunk=>{size+=chunk.length;if(size>MAX_PREVIEW_BYTES){child.kill();finish(null);}else chunks.push(chunk);});
    child.on('close',code=>finish(code===0&&size>0?Buffer.concat(chunks):null));
    child.stdin.end(data);
  });
}


function validate({ store, scope, requesterId, limit = 20 }) {
  if (!store || typeof store.recentGeneratedCandidates !== 'function'
      || typeof store.readResult !== 'function') throw new TypeError('task_files_store_invalid');
  if (!scope || scope.kind !== 'private' || scope.enabled !== true || scope.paused !== false || scope.authorized !== true)
    throw new TypeError('task_files_scope_invalid');
  if (typeof requesterId !== 'string' || !/^[1-9]\d*$/.test(requesterId)) throw new TypeError('task_files_requester_invalid');
  if (!Number.isInteger(limit) || limit < 1 || limit > 50) throw new TypeError('task_files_limit_invalid');
}

// Suitable for QQ image selection: scoped candidates retain sender/message provenance,
// but never return a local path. The existing store validates the original artifact.
export function listTaskFiles({ store, scope, requesterId, limit = 20 } = {}) {
  validate({ store, scope, requesterId, limit });
  let candidates;
  try { candidates = store.recentGeneratedCandidates({ scope, requesterId, limit, resendOnly: false }); }
  catch { return fail('task_list_unavailable'); }
  return { status: 'ok', items: candidates.map(row => ({
    taskId: row.taskId,
    taskRef: row.taskRef,
    sourceSenderId: row.senderId,
    sourceMessageId: row.sourceMessageId,
    extension: String(row.relativePath ?? '').split('.').at(-1).toLowerCase(),
    status: 'ready',
    createdAt: row.createdAt,
    sha256: row.sha256,
    bytes: row.bytes,
    mediaType: row.mediaType,
  })) };
}

// Read bytes by stable task ID only. The task must still belong to the exact
// private route and source sender; DeferredTaskStore verifies path, size and hash.
export async function readTaskFile({ store, scope, requesterId, taskId, variant = 'original' } = {}) {
  validate({ store, scope, requesterId, limit: 1 });
  if (typeof taskId !== 'string' || !TASK.test(taskId)) return fail('task_id_invalid');
  if (!['original','preview'].includes(variant)) return fail('variant_invalid');
  let row;
  try { row = store.db.prepare('SELECT * FROM deferred_tasks WHERE task_id=?').get(taskId); }
  catch { return fail('task_lookup_unavailable'); }
  if (!row || row.session_id !== scope.sessionId || row.bot_id !== scope.botId
      || row.conversation_kind !== 'private' || row.conversation_id !== scope.conversationId)
    return { status: 'not_found', taskId };
  let input, descriptor;
  try { input = JSON.parse(row.input_json); descriptor = JSON.parse(row.result_json); }
  catch { return { status: 'unavailable', code: 'task_result_unavailable', taskId }; }
  if (input?.capability !== 'drawing' || String(input?.sourceSenderId ?? '') !== requesterId
      || !['string','number'].includes(typeof input?.sourceMessageId) || !String(input.sourceMessageId).trim())
    return { status: 'not_found', taskId };
  if (!row.result_id || !row.result_hash || !descriptor || descriptor.kind !== 'file')
    return { status: row.status === 'ready' ? 'unavailable' : 'not_completed', taskId };
  const expectedPaths = ['png','jpg','jpeg'].map(ext => `image-artifacts/${taskId}/artifact.${ext}`);
  if (!expectedPaths.includes(descriptor.path)) return fail('artifact_path_invalid');
  try {
    const result = store.readResult(taskId, { scope });
    if (!result || result.kind !== 'file' || !Buffer.isBuffer(result.data)) return fail('result_unavailable');
    const actual = digest(result.data);
    if (!SHA.test(row.result_hash) || actual !== row.result_hash || actual !== descriptor.sha256
        || result.data.length !== descriptor.bytes || result.mediaType !== descriptor.mediaType)
      return fail('result_integrity_failed');
    const preview = await derivePreview(result.data);
    if (!preview) return { status: 'corrupt', code: 'image_decode_failed', taskId };
    const output = variant === 'original' ? result.data : preview;
    const outputMedia = variant === 'original' ? result.mediaType : (preview.subarray(0,8).equals(Buffer.from([0x89,0x50,0x4e,0x47,0x0d,0x0a,0x1a,0x0a]) ) ? 'image/png' : 'image/jpeg');
    return { status: 'ok', taskId, taskRef: input.sourceTaskRef ?? row.request_id,
      sourceSenderId: input.sourceSenderId, sourceMessageId: String(input.sourceMessageId),
      ...(typeof input.parentTaskId === 'string' ? { parentTaskId: input.parentTaskId } : {}),
      ...(typeof input.drawingIntent === 'string' ? { drawingIntent: input.drawingIntent } : {}),
      ...(typeof input.request === 'string' ? { requestSummary: input.request.slice(0, 240) } : {}),
      resultId: row.result_id, sha256: digest(output), sourceSha256: actual, bytes: output.length, sourceBytes: result.data.length,
      mediaType: outputMedia, extension: String(descriptor.path).split('.').at(-1).toLowerCase(), variant, data: output };
  } catch (error) {
    return fail(error?.code === 'scope_mismatch' ? 'scope_mismatch' : 'result_unavailable');
  }
}
