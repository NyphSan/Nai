// Owns only an authenticated Desktop gateway. Never spawns/stops a CLI or QQ.
import fs from 'node:fs';
import path from 'node:path';
import http from 'node:http';
import {randomBytes,timingSafeEqual} from 'node:crypto';
import {openDesktopGateway} from './desktop_gateway.mjs';
import {desktopToolsConfig,currentDesktopToolsBinding} from './desktop_tools_config.mjs';
const project=path.resolve(import.meta.dirname,'../../..');
const profile=path.join(project,'outputs/2026-10-27-gpt-companion-roadmap/runtime-data');
const root=path.join(profile,'qq-worker-state');
const directory=path.join(root,'desktop-adapter-20261101-r1');
const config=JSON.parse(fs.readFileSync(path.join(project,'outputs/2026-10-31-tulpa-removal/desktop-connection.prepare.json'),'utf8'));
const state=path.resolve(config.stateDir);
if(path.dirname(state)!==root||!/^desktop-transport-[a-z0-9-]+$/.test(path.basename(state))||fs.realpathSync(state)!==state||fs.existsSync(directory))throw Error('adapter_scope_refused');
const service=JSON.parse(fs.readFileSync(path.join(state,'service.json'),'utf8'));
const owner=JSON.parse(fs.readFileSync(path.join(state,'owner.json'),'utf8'));
const control=new URL(service.control_url);
if(control.protocol!=='http:'||control.hostname!=='127.0.0.1'||owner.instance!==service.instance||owner.host_pid!==service.host_pid||owner.cli_sha256!==config.expectedCliSha256)throw Error('adapter_owner_unverified');
async function verify(){
 const reply=await fetch(new URL('/status',control),{headers:{Authorization:'Bearer '+service.control_token},signal:AbortSignal.timeout(2000)});
 const actual=await reply.json();
 if(!reply.ok||!actual.ready||!actual.host_alive||actual.instance!==service.instance||actual.pid!==service.pid||actual.host_pid!==service.host_pid)throw Error('adapter_host_unavailable');
}
await verify();
fs.mkdirSync(directory,{mode:0o700});
const token=randomBytes(40).toString('base64url'),instance=randomBytes(40).toString('base64url');
const gateway=await openDesktopGateway({upstreamUrl:owner.upstream_url,upstreamToken:owner.upstream_token,desktopToken:token,profileRoot:profile,ordinaryThreadConfig:config=>desktopToolsConfig(config,currentDesktopToolsBinding())});
let closing=false,checking=false;
const write=(name,value)=>fs.writeFileSync(path.join(directory,name),JSON.stringify(value),{flag:'wx',mode:0o600});
const close=async()=>{
 if(closing)return;closing=true;clearInterval(monitor);
 for(const name of ['adapter.json','desktop.json'])try{fs.unlinkSync(path.join(directory,name));}catch(error){if(error.code!=='ENOENT')throw error;}
 await gateway.close();await new Promise(r=>server.close(r));
 write('stopped.json',{schema:'companion-desktop-adapter-stopped-v1',instance,pid:process.pid,host_stopped:false});
};
const server=http.createServer(async(req,res)=>{
 const expected=Buffer.from('Bearer '+token),actual=Buffer.from(req.headers.authorization??'');
 if(expected.length!==actual.length||!timingSafeEqual(expected,actual)){res.writeHead(403);res.end();return;}
 if(req.method==='GET'&&req.url==='/status'){
  try{await verify();res.setHeader('Content-Type','application/json');res.end(JSON.stringify({ready:!closing,pid:process.pid,instance,host_instance:service.instance,host_pid:service.host_pid}));}catch{res.writeHead(503);res.end('{}');}return;
 }
 if(req.method==='POST'&&req.url==='/stop'){res.end('{}');setImmediate(()=>{void close();});return;}
 res.writeHead(404);res.end();
});
await new Promise((resolve,reject)=>{server.once('error',reject);server.listen(0,'127.0.0.1',resolve);});
write('adapter.json',{schema:'companion-desktop-adapter-v1',instance,pid:process.pid,host_instance:service.instance,host_pid:service.host_pid,control_url:`http://127.0.0.1:${server.address().port}`,control_token:token});
write('desktop.json',{schema:'companion-desktop-launch-v1',instance,environment:{CODEX_APP_SERVER_WS_URL:`ws://127.0.0.1:${gateway.port}/desktop/${token}`}});
const monitor=setInterval(async()=>{if(checking||closing)return;checking=true;try{await verify();}catch{void close();}finally{checking=false;}},2000);
for(const signal of ['SIGINT','SIGTERM'])process.once(signal,()=>{void close();});
console.log(JSON.stringify({status:'adapter_ready',pid:process.pid,owns_host:false,qq_started:false}));
