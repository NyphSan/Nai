import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const PERSONA_ID = 'wakaba_mutsumi';
const MAX_OUTPUT = 64 * 1024;
const LEARNING_SCRIPT = fileURLToPath(new URL('./companion_learning.py', import.meta.url));

function safeResult(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)
      || !['recorded', 'ok', 'empty', 'refused'].includes(value.status)) {
    return { status: 'refused', code: 'adapter_unavailable' };
  }
  return value;
}

export function createLearningAdapter({ root, sessionId, kind, conversationId, botId,
  pythonExecutable = process.env.COMPANION_PYTHON_EXECUTABLE || 'python',
  dispatch = null, observeQueue = null } = {}) {
  const scope = Object.freeze({ personaId: PERSONA_ID, sessionId, kind, conversationId, botId });
  const run = dispatch ?? ((operation, payload) => {
    let result;
    try {
      result = spawnSync(pythonExecutable, ['-X', 'utf8', LEARNING_SCRIPT], {
        cwd: process.cwd(), encoding: 'utf8', windowsHide: true, timeout: 10_000,
        maxBuffer: MAX_OUTPUT, input: JSON.stringify({ root, scope, operation, payload }),
      });
      if (result.error || result.status !== 0 || typeof result.stdout !== 'string') {
        return { status: 'refused', code: 'adapter_unavailable' };
      }
      const lines = result.stdout.trim().split(/\r?\n/);
      if (lines.length !== 1) return { status: 'refused', code: 'adapter_unavailable' };
      return safeResult(JSON.parse(lines[0]));
    } catch {
      return { status: 'refused', code: 'adapter_unavailable' };
    }
  });
  const serial = observeQueue ?? { tail: Promise.resolve() };
  const observe = (payload) => {
    const next = serial.tail.catch(() => {}).then(() => run('observe', payload));
    serial.tail = next;
    return next.catch(() => ({ status: 'refused', code: 'adapter_unavailable' }));
  };
  const context = async (query = '', {speakerId,toolCapability}={}) => {
    await serial.tail.catch(() => {});
    try { return safeResult(await run('context', { query: String(query ?? '').slice(0, 300),
      ...(speakerId==null?{}:{speaker_id:String(speakerId)}),
      ...(toolCapability==null?{}:{tool_capability:toolCapability}) })); }
    catch { return { status: 'refused', code: 'adapter_unavailable' }; }
  };
  const memory = async (args, {speakerId}={}) => {
    if (!args || typeof args !== 'object' || Array.isArray(args)) return { status: 'refused', code: 'invalid_request' };
    const { runId: _runId, actionId, ...toolArgs } = args;
    if (typeof actionId !== 'string' || !/^act_[0-9a-f]{64}$/.test(actionId)) return { status: 'refused', code: 'invalid_request' };
    if(toolArgs.operation==='recall'&&speakerId!=null){
      const value=await context(toolArgs.query,{speakerId});
      if(!['ok','empty'].includes(value.status))return value;
      return {status:'ok',entries:value.entries??[],...(value.experiences?{experiences:value.experiences}:{})};
    }
    const reflecting=toolArgs.operation==='reflect_relationship';
    if(reflecting&&(speakerId==null||Object.hasOwn(toolArgs,'speaker_id')))return {status:'refused',code:'invalid_request'};
    try { return safeResult(await run('action', { ...toolArgs, action_id: actionId,
      ...(reflecting?{speaker_id:String(speakerId)}:{}) })); }
    catch { return { status: 'refused', code: 'adapter_unavailable' }; }
  };
  const status = async () => {
    try { return safeResult(await run('status', {})); }
    catch { return { status: 'refused', code: 'adapter_unavailable' }; }
  };
  return Object.freeze({ scope, observe, context, memory, status, flush: () => serial.tail.catch(() => {}) });
}

export function learningObservation({ job, kind, conversationId, senderId, text }) {
  const source = String(job?.message_id ?? '');
  const digest = String(job?.input_sha256 ?? '');
  if (!source || !digest || !senderId) return null;
  return { source_id: source, digest, sender_id: String(senderId), text: String(text ?? '').slice(0, 1200),
    ...(Number.isSafeInteger(job?.event_time) ? { time: new Date(job.event_time * 1000).toISOString() } : {}) };
}
