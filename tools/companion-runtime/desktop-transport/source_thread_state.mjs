// Read-only, bounded lifecycle probe. No resume/start/interrupt or tool calls.
import fs from 'node:fs';
import path from 'node:path';
import WebSocket from 'ws';

let socket;
const pending = new Map();
const deadline = setTimeout(() => { socket?.terminate(); process.exit(2); }, 10000);
try {
  const [file, threadId] = process.argv.slice(2);
  if (!/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(threadId ?? '') ||
      fs.lstatSync(file).isSymbolicLink() || fs.statSync(file).size > 16384) throw Error();
  const descriptor = JSON.parse(fs.readFileSync(file, 'utf8'));
  const serviceFile = path.join(path.dirname(file), 'service.json');
  if (fs.lstatSync(serviceFile).isSymbolicLink() || fs.statSync(serviceFile).size > 16384) throw Error();
  const service = JSON.parse(fs.readFileSync(serviceFile, 'utf8'));
  if (descriptor.schema !== 'companion-shared-host-v1' || service.schema !== 'companion-shared-service-v1' ||
      service.instance !== descriptor.instance || service.host_pid !== descriptor.host_pid) throw Error();
  const control = new URL(service.control_url), upstream = new URL(descriptor.upstream_url);
  if (control.protocol !== 'http:' || upstream.protocol !== 'ws:' ||
      [control, upstream].some(u => u.hostname !== '127.0.0.1' || !u.port || u.username || u.password) ||
      [service.control_token, descriptor.upstream_token].some(t => typeof t !== 'string' || t.length < 32)) throw Error();
  const response = await fetch(new URL('/status', control), {
    headers: {Authorization: 'Bearer ' + service.control_token}, signal: AbortSignal.timeout(2000)});
  const actual = await response.json();
  if (!response.ok || !actual.ready || !actual.host_alive || actual.instance !== descriptor.instance ||
      actual.pid !== service.pid || actual.host_pid !== descriptor.host_pid) throw Error();
  socket = new WebSocket(upstream, {headers: {Authorization: 'Bearer ' + descriptor.upstream_token},
    handshakeTimeout: 2000, maxPayload: 1024 * 1024, perMessageDeflate: false});
  socket.on('error', () => {});
  socket.on('message', raw => {
    try {
      const value = JSON.parse(raw);
      if (!value.method && pending.has(value.id)) pending.get(value.id)(value);
      // Notifications and server requests are deliberately never answered.
    } catch { socket.terminate(); }
  });
  await new Promise((resolve, reject) => { socket.once('open', resolve); socket.once('error', reject); });
  let seq = 0;
  const call = (method, params) => new Promise((resolve, reject) => {
    const id = ++seq, timer = setTimeout(() => { pending.delete(id); reject(Error()); }, 2500);
    pending.set(id, value => { clearTimeout(timer); pending.delete(id); value.error ? reject(Error()) : resolve(value.result); });
    socket.send(JSON.stringify({id, method, params}));
  });
  await call('initialize', {clientInfo: {name: 'companion-source-lifecycle', version: '1'}, capabilities: {experimentalApi: true}});
  socket.send(JSON.stringify({method: 'initialized'}));
  const result = await call('thread/read', {threadId, includeTurns: false});
  if (result.thread?.id !== threadId || !['idle', 'notLoaded', 'active', 'systemError'].includes(result.thread?.status?.type)) throw Error();
  process.stdout.write(JSON.stringify({thread_id: threadId, status: result.thread.status.type, read_only: true}) + '\n');
} catch {
  process.stdout.write(JSON.stringify({status: 'unavailable', read_only: true}) + '\n');
  process.exitCode = 2;
} finally {
  clearTimeout(deadline);
  socket?.terminate();
}
