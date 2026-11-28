import fs from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';

// qq_start_task accepts at most 1200 prompt characters; keep the capability aligned.
const MAX_PROMPT_CHARS = 1_200;
const MAX_LYRICS_CHARS = 2_000;
const MAX_NOTES = 120;
const MAX_TOTAL_DURATION_MS = 60_000;
const MAX_WAV_BYTES = 25 * 1024 * 1024;

function outcome(outcomeName, code, summary, effectCertainty) {
  return { kind:'outcome', outcome:outcomeName, code, summary, effect_certainty:effectCertainty };
}

function parseSingingPrompt(prompt) {
  if (typeof prompt !== 'string' || prompt.length > MAX_PROMPT_CHARS) return null;
  let value;
  try { value = JSON.parse(prompt); } catch { return null; }
  if (!value || typeof value !== 'object' || Array.isArray(value)
      || Object.keys(value).sort().join(',') !== 'lyrics,notes'
      || typeof value.lyrics !== 'string' || value.lyrics.trim().length === 0
      || value.lyrics.length > MAX_LYRICS_CHARS || /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(value.lyrics)
      || !Array.isArray(value.notes) || value.notes.length < 1 || value.notes.length > MAX_NOTES) return null;
  let totalDurationMs = 0;
  for (const note of value.notes) {
    if (!note || typeof note !== 'object' || Array.isArray(note)
        || Object.keys(note).sort().join(',') !== 'durationMs,midi'
        || !Number.isInteger(note.midi) || note.midi < 0 || note.midi > 127
        || !Number.isInteger(note.durationMs) || note.durationMs < 50 || note.durationMs > 5_000) return null;
    totalDurationMs += note.durationMs;
    if (totalDurationMs > MAX_TOTAL_DURATION_MS) return null;
  }
  return { lyrics:value.lyrics, notes:value.notes.map(({midi,durationMs})=>({midi,durationMs})), totalDurationMs };
}

function isWithin(root, target) {
  const relative = path.relative(root, target);
  return relative !== '' && relative !== '..' && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative);
}

function validateIsolatedWav(rendered, task, artifactRoot) {
  if (!rendered || typeof rendered !== 'object' || Array.isArray(rendered)) return null;
  const expectedPath = `singing-artifacts/${task.taskId}/artifact.wav`;
  if (rendered.path !== expectedPath || rendered.mediaType !== 'audio/wav'
      || !Number.isSafeInteger(rendered.bytes) || rendered.bytes < 44 || rendered.bytes > MAX_WAV_BYTES
      || typeof rendered.sha256 !== 'string' || !/^[a-f0-9]{64}$/i.test(rendered.sha256)) return null;
  const root = path.resolve(artifactRoot);
  const fullPath = path.join(root,'singing-artifacts',task.taskId,'artifact.wav');
  const directory = path.dirname(fullPath);
  let stat;
  try {
    const realRoot = fs.realpathSync(root);
    const real = fs.realpathSync(fullPath);
    if (real !== fullPath || !isWithin(realRoot, real)) return null;
    for (const candidate of [path.join(root,'singing-artifacts'),directory,fullPath]) {
      const part = fs.lstatSync(candidate);
      if (part.isSymbolicLink()) return null;
    }
    stat = fs.statSync(fullPath);
    if (!stat.isFile() || stat.nlink !== 1 || stat.size !== rendered.bytes) return null;
  } catch { return null; }
  let bytes;
  try { bytes = fs.readFileSync(fullPath); } catch { return null; }
  if (bytes.length !== rendered.bytes || bytes.length > MAX_WAV_BYTES
      || bytes.toString('ascii',0,4) !== 'RIFF' || bytes.toString('ascii',8,12) !== 'WAVE'
      || bytes.readUInt32LE(4) !== bytes.length - 8
      || createHash('sha256').update(bytes).digest('hex') !== rendered.sha256.toLowerCase()) return null;
  let hasFormat = false;
  let hasData = false;
  let offset=12;
  for (; offset+8<=bytes.length;) {
    const chunk = bytes.toString('ascii',offset,offset+4);
    const size = bytes.readUInt32LE(offset+4);
    const end = offset+8+size;
    if (end > bytes.length) return null;
    if (chunk === 'fmt ' && size >= 16) hasFormat = true;
    if (chunk === 'data' && size > 0) hasData = true;
    offset = end + (size & 1);
  }
  if (offset !== bytes.length || !hasFormat || !hasData) return null;
  return { kind:'file', path:rendered.path, bytes:rendered.bytes, sha256:rendered.sha256.toLowerCase(), mediaType:'audio/wav' };
}

/**
 * Build an opt-in singing capability for createCharacterTaskRuntime.
 * `artifactRoot` is the caller-trusted DeferredTaskStore directory. `render`
 * may declare bytes and a digest, but cannot choose which path is read. It must
 * write under singing-artifacts/<taskId>/artifact.wav. The store rechecks root,
 * path, size, and hash when committing the result.
 */
export function createSingingCapability({render,artifactRoot}={}) {
  return async function sing({scope,task,prompt,runId}={}) {
    if (typeof render !== 'function') {
      return outcome('refused','singing_provider_unavailable','尚未配置演唱 provider。','not_started');
    }
    if (typeof artifactRoot !== 'string' || artifactRoot.length === 0 || !path.isAbsolute(artifactRoot)) {
      return outcome('refused','singing_artifact_root_unavailable','缺少可信的隔离产物目录。','not_started');
    }
    if (!scope || !task || typeof task.taskId !== 'string' || !/^[a-f0-9-]{16,80}$/i.test(task.taskId)
        || typeof runId !== 'string' || runId.length === 0 || runId.length > 200) {
      return outcome('refused','singing_task_invalid','演唱任务上下文无效。','not_started');
    }
    const input = parseSingingPrompt(prompt);
    if (!input) return outcome('refused','singing_prompt_invalid','歌词或 MIDI 输入格式无效或超出上限。','not_started');
    let rendered;
    try {
      rendered = await render({scope,task,prompt:input.lyrics,lyrics:input.lyrics,notes:input.notes,
        durationMs:input.totalDurationMs,outputPath:path.join(path.resolve(artifactRoot),'singing-artifacts',task.taskId,'artifact.wav'),runId});
    } catch {
      return outcome('failed','singing_provider_failed','演唱 provider 执行失败，未确认可交付 WAV。','uncertain');
    }
    const file = validateIsolatedWav(rendered,task,artifactRoot);
    if (!file) return outcome('failed','singing_artifact_invalid','provider 未返回通过校验的任务隔离 WAV。','uncertain');
    return file;
  };
}
