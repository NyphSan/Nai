import {liveRpc} from 'file:///E:/dev/DSH/external-agent/controller.mjs';
try {
  const rpc = await liveRpc();
  await rpc('session/list', {_request:{}});
  console.log('DSH: authenticated RPC connected (no model request)');
} catch {
  console.log('DSH: not connected; check Desktop startup and configured gateway');
  process.exitCode=2;
}
