import { createHash } from 'node:crypto';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const MAX_BYTES = 3 * 1024 * 1024;
const MAX_ORIGINAL_BYTES = 25 * 1024 * 1024;
const PYTHON='C:/Users/LocalUser/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe';
const DERIVATIVE_SCRIPT=fileURLToPath(new URL('./companion_task_preview_image.py',import.meta.url));
const MAX_OBSERVATION = 240;
const HASH_RE = /^[a-f0-9]{64}$/;
const ACTION_ID_RE = /^act_[0-9a-f]{64}$/;
const PNG_SIGNATURE = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

function sha256(data) { return createHash('sha256').update(data).digest('hex'); }

function unavailable(code) { return { status: 'unavailable', code }; }
function refused(code) { return { status: 'refused', code }; }

export function inspectResult(result, expectedHash, maxBytes = MAX_BYTES) {
  if (!result || result.kind !== 'file' || !Buffer.isBuffer(result.data)) return { code: 'result_unavailable' };
  const data = result.data;
  if (data.length === 0 || data.length > maxBytes) return { code: 'image_size_invalid' };
  if (typeof expectedHash !== 'string' || !HASH_RE.test(expectedHash)
      || typeof result.sha256 !== 'string' || result.sha256 !== expectedHash) return { code: 'hash_mismatch' };
  if (sha256(data) !== expectedHash) return { code: 'hash_mismatch' };

  const png = data.length >= PNG_SIGNATURE.length && data.subarray(0, PNG_SIGNATURE.length).equals(PNG_SIGNATURE);
  const jpeg = data.length >= 3 && data[0] === 0xff && data[1] === 0xd8 && data[2] === 0xff;
  if (!png && !jpeg) return { code: 'image_signature_invalid' };
  const mimeType = png ? 'image/png' : 'image/jpeg';
  if (result.mediaType !== mimeType) return { code: 'media_type_mismatch' };
  return { data, mimeType };
}

function derivePreview(data) {
  return new Promise(resolve=>{
    let child;
    try{child=spawn(PYTHON,['-B',DERIVATIVE_SCRIPT],{stdio:['pipe','pipe','ignore'],windowsHide:true});}
    catch{return resolve(null);}
    const chunks=[];let size=0,settled=false;
    const finish=value=>{if(settled)return;settled=true;clearTimeout(timer);resolve(value);};
    const timer=setTimeout(()=>{child.kill();finish(null);},8000);
    child.on('error',()=>finish(null));
    child.stdin.on('error',()=>{});
    child.stdout.on('data',chunk=>{
      size+=chunk.length;
      if(size>MAX_BYTES){child.kill();finish(null);}
      else chunks.push(chunk);
    });
    child.on('close',code=>finish(code===0&&size>0?Buffer.concat(chunks):null));
    child.stdin.end(data);
  });
}

export function createTaskPreview({ readResult, expectedHash, taskId, resultId, recordExperience,
  transportBinding = null, canRecover = null } = {}) {
  if (typeof readResult !== 'function' || typeof recordExperience !== 'function'
      || !HASH_RE.test(expectedHash ?? '') || typeof taskId !== 'string' || !taskId
      || typeof resultId !== 'string' || !resultId) throw new TypeError('task_preview_config_invalid');

  // Action IDs are memoized per bound adapter so an attempted persistent write is never repeated here.
  const actions = new Map();
  let writeQueue = Promise.resolve();
  let checked = false;
  let recovered = false;
  let previewResponse = null;
  let nativeTurnId = null;

  // Recover is an additional disclosure of the original image. Production callers
  // must supply a host-owned guard that proves the current scope is still eligible
  // and that no send has been attempted. A missing or failing guard denies it.
  const recoveryAllowed = async () => {
    if (typeof canRecover !== 'function') return false;
    try {
      return await canRecover({ taskId, resultId, sha256: expectedHash }) === true;
    } catch {
      return false;
    }
  };

  const sameBinding = value => value && transportBinding && typeof value === 'object'
    && !Array.isArray(value) && Object.keys(value).length === Object.keys(transportBinding).length
    && Object.entries(transportBinding).every(([key, expected]) => value[key] === expected);

  const readChecked = async () => {
    let result;
    try { result = await readResult(); } catch { return { error: 'result_unavailable' }; }
    const inspected = inspectResult(result, expectedHash, MAX_ORIGINAL_BYTES);
    return inspected.code ? { error: inspected.code } : { data: inspected.data, mimeType: inspected.mimeType };
  };

  const recover = async () => {
    const checked = await readChecked();
    if (checked.error) return { response: unavailable(checked.error) };
    const derived=checked.data.length>MAX_BYTES;
    const data=derived?await derivePreview(checked.data):checked.data;
    if(!data)return {response:unavailable('preview_derivative_unavailable')};
    const mimeType=derived?(data.subarray(0,8).equals(PNG_SIGNATURE)?'image/png':'image/jpeg'):checked.mimeType;
    return {
      checked,
      response: {
        status: 'ok',
        task_id: taskId,
        result_id: resultId,
        sha256: expectedHash,
        ...(derived?{preview_kind:'bounded_derivative',preview_sha256:sha256(data)}:{}),
        preview_image: { mime_type:mimeType, data_base64:data.toString('base64') },
      },
    };
  };

  const previewAction = async function taskPreviewAction({ operation, observation, actionId } = {}) {
    if (operation === 'check') {
      const checkResult = await readChecked();
      const usable = !checkResult.error;
      checked = usable;
      return usable
        ? { status: 'ok', task_id: taskId, result_id: resultId, sha256: expectedHash, usable: true }
        : unavailable(checkResult.error);
    }
    if (operation === 'recover') {
      // Repeated recover calls in one role turn reuse the exact same validated
      // bytes, but only while the host guard still confirms no send was attempted.
      if (previewResponse) {
        if (!await recoveryAllowed()) return refused('recover_not_authorized');
        return { ...previewResponse, replayed: true };
      }
      if (!checked) return refused('check_required');
      checked = false;
      if (!await recoveryAllowed()) return refused('recover_not_authorized');
      const result = await recover();
      if (!await recoveryAllowed()) return refused('recover_not_authorized');
      recovered = Boolean(result.checked);
      if (recovered) previewResponse = result.response;
      return result.response;
    }
    if (operation !== 'verify') return refused('operation_invalid');

    if (typeof actionId !== 'string' || !ACTION_ID_RE.test(actionId)) return refused('action_id_required');
    if (typeof observation !== 'string' || observation.length === 0
        || Array.from(observation).length > MAX_OBSERVATION || /[\u0000-\u001f\u007f-\u009f]/.test(observation)) {
      return refused('observation_invalid');
    }
    observation = observation.trim();
    if (!observation || Array.from(observation.replace(/[\s，。！？、,.!?]/g, '')).length < 3
        || /^(我看到了|我看过了|看到了|已看图|我觉得不错|看起来不错|画得很好)[。！!]?$/u.test(observation))
      return refused('observation_invalid');
    const requestHash = sha256(Buffer.from(observation, 'utf8'));
    const previous = actions.get(actionId);
    if (previous) {
      if (previous.requestHash !== requestHash) return refused('action_id_conflict');
      if (previous.state === 'succeeded') {
        return { ...previous.response, status: 'duplicate', replayed: true };
      }
      return previous.promise.then(response => response.status === 'recorded'
        ? { ...response, status: 'duplicate', replayed: true }
        : response);
    }
    if (!recovered && !nativeTurnId) return refused('recover_required');
    const previewMode = recovered ? (previewResponse?.preview_kind==='bounded_derivative'?'recovered_preview':'recovered_original') : 'native_attachment';
    recovered = false;
    previewResponse = null;

    const entry = { requestHash, state: 'pending', promise: null };
    const run = async () => {
      // Verification requires a fresh authoritative read after rebuilding the preview.
      const verified = await readChecked();
      if (verified.error) return unavailable(verified.error);

      let receipt;
      let writeFailure = 'experience_write_refused';
      entry.writeAttempted = true;
      try {
        receipt = await recordExperience({ taskId, resultId, sha256: expectedHash, observation, actionId, previewMode });
      } catch {
        writeFailure = 'experience_write_failed';
      }
      const recorded = ['recorded', 'duplicate'].includes(receipt?.status);
      const response = {
          status: recorded ? receipt.status : 'ok',
          task_id: taskId,
          result_id: resultId,
          sha256: expectedHash,
          preview_verified: true,
          preview_mode: previewMode,
          experience_recorded: recorded,
          ...(!recorded ? { code: writeFailure } : {}),
          observation: { text: observation, source: 'role_statement' },
        };
        entry.state = recorded ? 'succeeded' : 'finished';
        entry.response = response;
        return response;
    };

    entry.promise = writeQueue.catch(() => {}).then(run).then(response => {
      if (!entry.writeAttempted) actions.delete(actionId);
      return response;
    });
    actions.set(actionId, entry);
    writeQueue = entry.promise.catch(() => {});
    return entry.promise;
  };
  previewAction.registerTransport = (binding, turnId) => {
    if (!sameBinding(binding) || typeof turnId !== 'string' || !turnId || turnId.length > 200
        || /[\u0000-\u001f]/.test(turnId) || nativeTurnId !== null) return false;
    nativeTurnId = turnId;
    return true;
  };
  return previewAction;
}
