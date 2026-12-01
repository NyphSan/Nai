import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const PERSONA_ID = 'wakaba_mutsumi';
const MAX_OUTPUT = 64 * 1024;
const LEARNING_SCRIPT = fileURLToPath(new URL('./companion_memory_adapter.py', import.meta.url));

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
  const run = dispatch ?? ((operation, payload) => new Promise(resolve => {
    let child, timer, done=false, output='';
    const finish=value=>{if(done)return;done=true;clearTimeout(timer);resolve(value);};
    const fail=()=>{child?.kill();finish({status:'refused',code:'adapter_unavailable'});};
    try{
      child=spawn(pythonExecutable,['-X','utf8',LEARNING_SCRIPT],{
        cwd:process.cwd(),windowsHide:true,stdio:['pipe','pipe','ignore']});
      timer=setTimeout(fail,payload.memory_view?40_000:10_000);
      child.stdout.setEncoding('utf8');
      child.stdout.on('data',chunk=>{output+=chunk;if(Buffer.byteLength(output,'utf8')>MAX_OUTPUT)fail();});
      child.on('error',fail);
      child.stdin.on('error',fail);
      child.on('close',code=>{
        if(done)return;
        if(code!==0)return fail();
        try{const lines=output.trim().split(/\r?\n/);if(lines.length!==1)return fail();finish(safeResult(JSON.parse(lines[0])));}
        catch{fail();}
      });
      child.stdin.end(JSON.stringify({root,scope,operation,payload:{...payload,
        ...(payload.memory_view?{semantic_recall:true}:{})}}));
    }catch{fail();}
  }));
  const serial = observeQueue ?? { tail: Promise.resolve() };
  const observe = (payload) => {
    const next = serial.tail.catch(() => {}).then(() => run('observe', payload));
    serial.tail = next;
    return next.catch(() => ({ status: 'refused', code: 'adapter_unavailable' }));
  };
  const context = async (query = '', {speakerId,toolCapability,memoryView=false,requestId}={}) => {
    await serial.tail.catch(() => {});
    try { return safeResult(await run('context', { query: String(query ?? '').slice(0, 300),
      ...(speakerId==null?{}:{speaker_id:String(speakerId)}),
      ...(memoryView?{memory_view:true}:{}),
      ...(memoryView&&typeof requestId==='string'?{request_id:requestId}:{}),
      ...(toolCapability==null?{}:{tool_capability:toolCapability}) })); }
    catch { return { status: 'refused', code: 'adapter_unavailable' }; }
  };
  const memory = async (args, {speakerId,requestId}={}) => {
    if (!args || typeof args !== 'object' || Array.isArray(args)) return { status: 'refused', code: 'invalid_request' };
    const { runId: _runId, actionId, ...toolArgs } = args;
    if (typeof actionId !== 'string' || !/^act_[0-9a-f]{64}$/.test(actionId)) return { status: 'refused', code: 'invalid_request' };
    if(toolArgs.operation==='recall'){
      const value=await context(toolArgs.query,{speakerId,memoryView:true,requestId});
      if(!['ok','empty'].includes(value.status))return value;
      return {status:'ok',entries:value.entries??[],...(value.experiences?{experiences:value.experiences}:{}),
        ...(value.memory_view?{memory_view:value.memory_view}:{}),
        ...(value.semantic_recall_status?{semantic_recall_status:value.semantic_recall_status}:{})};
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
