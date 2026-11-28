import fs from 'node:fs';
import path from 'node:path';
import net from 'node:net';
import http from 'node:http';
import {spawn} from 'node:child_process';
import {createHash,randomBytes,timingSafeEqual} from 'node:crypto';
import WebSocket from 'ws';
import {openDesktopGateway} from './desktop_gateway.mjs';
import {BINDING_REVISION} from './ledger_bindings.mjs';
import {desktopToolsConfig,currentDesktopToolsBinding} from './desktop_tools_config.mjs';

const secret=()=>randomBytes(40).toString('base64url');
const equal=(a,b)=>{const x=Buffer.from(a??''),y=Buffer.from(b??'');return x.length===y.length&&timingSafeEqual(x,y);};
const privateJson=(file,value)=>fs.writeFileSync(file,JSON.stringify(value,null,2),{flag:'wx',mode:0o600});
async function freePort(){
 const server=net.createServer();await new Promise((resolve,reject)=>{server.once('error',reject);server.listen(0,'127.0.0.1',resolve);});
 const port=server.address().port;await new Promise(resolve=>server.close(resolve));return port;
}
async function waitListenerClosed(url){
 const address=new URL(url),deadline=Date.now()+6000;
 while(Date.now()<deadline){
  const listening=await new Promise(resolve=>{
   const socket=net.connect(Number(address.port),'127.0.0.1');let done=false;
   const finish=value=>{if(done)return;done=true;socket.destroy();resolve(value);};
   // Windows may take about a second to report ECONNREFUSED after exit.
   // A short timeout proves neither a listener nor its release.
   socket.setTimeout(1500,()=>finish(true));socket.on('connect',()=>finish(true));socket.on('error',()=>finish(false));
  });
  if(!listening)return;
  await new Promise(resolve=>setTimeout(resolve,25));
 }
 throw Error('shared_host_listener_still_present');
}
async function hostIsIdle(url,token){
 const ws=new WebSocket(url,{headers:{Authorization:'Bearer '+token},handshakeTimeout:700});
 const deadline=Date.now()+2500,pending=new Map();let sequence=0;
 try{
  await new Promise((resolve,reject)=>{ws.once('open',resolve);ws.once('error',reject);});
  ws.on('message',bytes=>{try{const m=JSON.parse(bytes);if(!m.method&&pending.has(m.id)){pending.get(m.id)(m);pending.delete(m.id);}}catch{}});
  const call=(method,params)=>new Promise((resolve,reject)=>{
   const id=++sequence,remaining=deadline-Date.now();if(remaining<=0){reject(Error('host_idle_unverified'));return;}
   const timer=setTimeout(()=>{pending.delete(id);reject(Error('host_idle_unverified'));},remaining);
   pending.set(id,m=>{clearTimeout(timer);m.error?reject(Error('host_idle_unverified')):resolve(m.result);});
   ws.send(JSON.stringify({id,method,params}));
  });
  await call('initialize',{clientInfo:{name:'companion-stop-preflight',version:'1'},capabilities:{experimentalApi:true}});
  ws.send(JSON.stringify({method:'initialized'}));
  let cursor;
  for(let page=0;page<10;page++){
   const list=await call('thread/loaded/list',{limit:100,...(cursor?{cursor}:{})});
   if(!Array.isArray(list.data))throw Error('host_idle_unverified');
   for(const id of list.data){
    const value=await call('thread/read',{threadId:id,includeTurns:false});
    if(!['idle','notLoaded'].includes(value.thread?.status?.type))return false;
   }
   if(!list.nextCursor)return true;cursor=list.nextCursor;
  }
  throw Error('host_idle_unverified');
 }finally{ws.close();}
}
async function verifyHost(url,token,child){
 const deadline=Date.now()+6000;
 while(Date.now()<deadline){
  if(child.exitCode!==null||child.signalCode!==null)throw Error('shared_host_exited_before_ready');
  const ok=await new Promise(resolve=>{
   const ws=new WebSocket(url,{headers:{Authorization:'Bearer '+token},handshakeTimeout:300});
   let done=false;
   const finish=value=>{if(done)return;done=true;clearTimeout(timer);ws.close();resolve(value);};
   const timer=setTimeout(()=>finish(false),700);
   ws.on('open',()=>ws.send(JSON.stringify({id:1,method:'initialize',params:{clientInfo:{name:'companion-service-preflight',version:'1'},capabilities:{experimentalApi:true}}})));
   ws.on('message',bytes=>{try{const m=JSON.parse(bytes);if(m.id===1)finish(!!m.result&&!m.error);}catch{finish(false);}});
   ws.on('error',()=>finish(false));ws.on('close',()=>finish(false));
  });
  if(ok)return;
  await new Promise(resolve=>setTimeout(resolve,50));
 }
 throw Error('shared_host_readiness_unverified');
}

/** Owns only its spawned app-server and gateway. Never starts Desktop or QQ.
 * stateDir must be new: stale ownership is diagnosed, never cleared/reused.
 */
export async function startSharedService({cliPath,expectedCliSha256,cwd,stateDir,profileRoot,env=process.env,fixture=false,extraArgs=[],isProtectedThread}){
 if(!/^[0-9a-f]{64}$/i.test(expectedCliSha256??'')||
    createHash('sha256').update(fs.readFileSync(cliPath)).digest('hex')!==expectedCliSha256.toLowerCase())throw Error('shared_host_cli_hash_mismatch');
 if((extraArgs.length||isProtectedThread)&&!fixture)throw Error('shared_host_fixture_override_refused');
 if(!path.isAbsolute(stateDir)||fs.existsSync(stateDir))throw Error('shared_host_state_already_exists');
 if(fs.realpathSync(path.dirname(stateDir))!==path.dirname(stateDir))throw Error('shared_host_state_parent_unverified');
 fs.mkdirSync(stateDir,{mode:0o700});
 const upstreamToken=secret(),desktopToken=secret(),controlToken=secret(),instance=secret();
 const tokenFile=path.join(stateDir,'upstream.token');
 fs.writeFileSync(tokenFile,upstreamToken,{flag:'wx',mode:0o600});
 let child,gateway,control,stopping,upstreamUrl,ready=false,childClosed=false;
 const ownedFiles=[tokenFile,path.join(stateDir,'owner.json'),path.join(stateDir,'desktop.json'),path.join(stateDir,'service.json')];
 const stop=(reason='requested')=>{
  if(stopping)return stopping;
  stopping=(async()=>{
   ready=false;
   const failures=[];
   // Withdraw credentials first; never leave a stale ready descriptor.
   for(const file of ownedFiles)try{fs.unlinkSync(file);}catch(error){if(error.code!=='ENOENT')failures.push('credential_withdrawal_failed');}
   if(gateway)try{await gateway.close();}catch{failures.push('gateway_close_failed');}
   if(control)try{await new Promise(resolve=>control.close(resolve));}catch{failures.push('control_close_failed');}
   if(child&&!childClosed){
    if(child.exitCode===null&&child.signalCode===null)child.kill();
    try{await new Promise((resolve,reject)=>{
     const timer=setTimeout(()=>reject(Error('shared_host_exit_unverified')),4000);
     child.once('close',()=>{clearTimeout(timer);resolve();});
    });}catch{failures.push('host_exit_unverified');}
   }
   if(upstreamUrl&&child)try{await waitListenerClosed(upstreamUrl);}catch{failures.push('listener_release_unverified');}
   privateJson(path.join(stateDir,'stopped.json'),{instance,pid:process.pid,host_pid:child?.pid??null,host_exited:!child||child.exitCode!==null||child.signalCode!==null,reason,stopped_at:new Date().toISOString(),failures});
   if(failures.length)throw Error('shared_host_cleanup_incomplete');
  })();return stopping;
 };
 try{
  const port=await freePort();upstreamUrl=`ws://127.0.0.1:${port}`;
  const childEnv={...env};delete childEnv.COMPANION_SHARED_HOST_DESCRIPTOR;delete childEnv.CODEX_APP_SERVER_WS_URL;
  child=spawn(cliPath,['app-server','--listen',upstreamUrl,'--ws-auth','capability-token','--ws-token-file',tokenFile,...extraArgs],{cwd,env:childEnv,windowsHide:true,stdio:['ignore','ignore','ignore']});
  child.once('close',()=>{childClosed=true;});
  child.on('error',()=>{void stop('host_error').catch(()=>{});});
  child.on('exit',()=>{if(ready)void stop('host_exit').catch(()=>{});});
  await verifyHost(upstreamUrl,upstreamToken,child);
  gateway=await openDesktopGateway({upstreamUrl,upstreamToken,desktopToken,...(!fixture?{ordinaryThreadConfig:config=>desktopToolsConfig(config,currentDesktopToolsBinding())}:{}),...(fixture&&isProtectedThread?{isProtectedThread}:{profileRoot})});
  control=http.createServer(async(req,res)=>{
   if(!equal(req.headers.authorization,'Bearer '+controlToken)){res.writeHead(403);res.end();return;}
   if(req.method==='GET'&&req.url==='/status'){
    res.setHeader('Content-Type','application/json');res.end(JSON.stringify({ready,instance,pid:process.pid,host_pid:child.pid,host_alive:child.exitCode===null&&child.signalCode===null,binding_revision:BINDING_REVISION}));return;
   }
   if(req.method==='POST'&&req.url==='/stop'){
    try{
     if(!await hostIsIdle(upstreamUrl,upstreamToken)){res.writeHead(409);res.end('{"status":"host_busy"}');return;}
    }catch{res.writeHead(503);res.end('{"status":"host_idle_unverified"}');return;}
    res.end('{"status":"stop_requested"}');setImmediate(()=>{void stop().catch(()=>{});});return;
   }
   res.writeHead(404);res.end();
  });
  await new Promise((resolve,reject)=>{control.once('error',reject);control.listen(0,'127.0.0.1',resolve);});
  privateJson(path.join(stateDir,'owner.json'),{schema:'companion-shared-host-v1',instance,host_pid:child.pid,cli_sha256:expectedCliSha256,upstream_url:upstreamUrl,upstream_token:upstreamToken});
  privateJson(path.join(stateDir,'desktop.json'),{schema:'companion-desktop-launch-v1',instance,environment:{CODEX_APP_SERVER_WS_URL:`ws://127.0.0.1:${gateway.port}/desktop/${desktopToken}`}});
  privateJson(path.join(stateDir,'service.json'),{schema:'companion-shared-service-v1',instance,pid:process.pid,host_pid:child.pid,created_at:new Date().toISOString(),control_url:`http://127.0.0.1:${control.address().port}`,control_token:controlToken});
  ready=true;
  return {stateDir,hostPid:child.pid,async stop(){await stop();},status(){return {ready,host_alive:child.exitCode===null&&child.signalCode===null};}};
 }catch(error){await stop('startup_failed');throw error;}
}
