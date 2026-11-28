// Preparation-only stdio adapter for the existing Python action client.
// It owns one socket, never a model/QQ consumer or the shared host process.
import fs from 'node:fs';
import readline from 'node:readline';
import WebSocket from 'ws';

let socket;
try {
 const descriptor=JSON.parse(fs.readFileSync(process.env.COMPANION_SHARED_HOST_DESCRIPTOR,'utf8'));
 const url=new URL(descriptor.upstream_url);
 if(url.protocol!=='ws:'||url.hostname!=='127.0.0.1'||url.username||url.password||
    typeof descriptor.upstream_token!=='string'||descriptor.upstream_token.length<32)throw Error();
 socket=new WebSocket(url,{headers:{Authorization:'Bearer '+descriptor.upstream_token},maxPayload:8*1024*1024,perMessageDeflate:false});
 const input=readline.createInterface({input:process.stdin,crlfDelay:Infinity});
 const queue=[],unbound=[];let closed=false,boundThread;
 const bindingRequests=new Set();
 const emit=value=>process.stdout.write(JSON.stringify(value)+'\n');
 const scoped=value=>{
  const id=value.params?.threadId??value.params?.thread?.id;
  return id===boundThread;
 };
 const finish=()=>{if(closed)return;closed=true;input.close();socket.close();};
 const timeout=setTimeout(()=>{process.exitCode=1;finish();},5000);
 socket.on('open',()=>{clearTimeout(timeout);for(const line of queue)socket.send(line);queue.length=0;});
 input.on('line',line=>{
  try{
   if(Buffer.byteLength(line)>2*1024*1024)throw Error();
   const value=JSON.parse(line);
   if(!value||typeof value!=='object'||Array.isArray(value))throw Error();
   if(['thread/start','thread/resume'].includes(value.method)){
    if(boundThread||bindingRequests.size)throw Error();
    bindingRequests.add(value.id);
   }else if(value.params?.threadId&&value.params.threadId!==boundThread)throw Error();
   if(socket.readyState===WebSocket.OPEN)socket.send(line);
   else if(queue.length<32)queue.push(line);else throw Error();
  }catch{process.exitCode=1;finish();}
 });
 input.on('close',finish);
 socket.on('message',(bytes,binary)=>{
  try{
   if(binary)throw Error();
   const value=JSON.parse(bytes.toString());
   if(!value||typeof value!=='object'||Array.isArray(value))throw Error();
   if(!value.method){
    if(bindingRequests.delete(value.id)){
     if(value.error){
      // A rejected bind is a protocol response, not an incomplete transport.
      // Preserve it for the caller's safe category/phase handling; never bind,
      // replay the request, or leak queued notifications from an unbound scope.
      if(typeof value.error!=='object'||Array.isArray(value.error)||
         !Number.isInteger(value.error.code)||typeof value.error.message!=='string'||value.result!==undefined)throw Error();
      emit(value);unbound.length=0;finish();return;
     }
     if(!value.result?.thread?.id)throw Error();
     boundThread=value.result.thread.id;emit(value);
     for(const event of unbound)if(scoped(event))emit(event);
     unbound.length=0;
    }else emit(value);
   }else if(boundThread){if(scoped(value))emit(value);}
   else if(bindingRequests.size){if(unbound.length>=64)throw Error();unbound.push(value);}
  }catch{process.exitCode=1;finish();}
 });
 socket.on('close',()=>{clearTimeout(timeout);finish();});
 socket.on('error',()=>{clearTimeout(timeout);process.exitCode=1;finish();});
} catch {
 process.stderr.write('shared_host_connection_refused\n');process.exitCode=1;
}
