import http from 'node:http';
import {timingSafeEqual} from 'node:crypto';
import WebSocket,{WebSocketServer} from 'ws';
import {ObserverBoundary} from '../companion_observer_boundary.mjs';
import {createLedgerThreadGuard} from './ledger_bindings.mjs';

/** Preparation component, not an installed Desktop startup replacement.
 * Protected thread bindings must come from the original task ledger.
 */
export async function openDesktopGateway({upstreamUrl,upstreamToken,desktopToken,isProtectedThread,profileRoot,port=0,ordinaryThreadConfig}) {
 if(profileRoot){
  if(isProtectedThread)throw Error('desktop_gateway_ambiguous_binding');
  isProtectedThread=createLedgerThreadGuard(profileRoot);
 }
 const url=new URL(upstreamUrl);
 if(url.protocol!=='ws:'||url.hostname!=='127.0.0.1'||url.username||url.password||
    !upstreamToken||desktopToken?.length<32||typeof isProtectedThread!=='function')throw Error('desktop_gateway_configuration_invalid');
 const server=http.createServer((_req,res)=>{res.writeHead(404);res.end();});
 const wss=new WebSocketServer({noServer:true,maxPayload:8*1024*1024,perMessageDeflate:false});
 const fronts=new Set();
 const statistics={protectedRpcSuppressed:0,protectedMutationRefused:0};
 server.on('upgrade',(req,socket,head)=>{
  const expected=Buffer.from('/desktop/'+desktopToken),actual=Buffer.from(req.url??'');
  if(req.headers.origin||actual.length!==expected.length||!timingSafeEqual(actual,expected)||fronts.size>=4){
   socket.end('HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n');return;
  }
  wss.handleUpgrade(req,socket,head,front=>wss.emit('connection',front));
 });
 wss.on('connection',front=>{
  fronts.add(front);
  const back=new WebSocket(url,{headers:{Authorization:'Bearer '+upstreamToken},maxPayload:8*1024*1024,perMessageDeflate:false});
  const queue=[],serverRequests=new Set();let closed=false;
  const sendFront=m=>{if(front.readyState===WebSocket.OPEN)front.send(JSON.stringify(m));};
  const close=()=>{if(closed)return;closed=true;clearTimeout(deadline);fronts.delete(front);front.close();back.close();};
  const deadline=setTimeout(close,5000);
  back.on('open',()=>{clearTimeout(deadline);for(const m of queue)back.send(JSON.stringify(m));queue.length=0;});
  front.on('message',(bytes,binary)=>{
   let m;try{if(binary)throw Error();m=JSON.parse(bytes.toString());if(!m||typeof m!=='object'||Array.isArray(m))throw Error();}catch{close();return;}
   try{
    if(typeof m.method!=='string'){
     // Only responses to server requests actually delivered on this connection.
     if(!serverRequests.delete(m.id))return;
    }else{
     const threadId=m.params?.threadId;
     const protectedThread=typeof threadId==='string'&&isProtectedThread(threadId);
     if(protectedThread&&!new ObserverBoundary(threadId).fromObserver(m)){
      statistics.protectedMutationRefused++;
      if(Object.hasOwn(m,'id'))sendFront({id:m.id,error:{code:-32601,message:'companion_thread_owned_by_original_worker'}});
      return;
     }
     if(!protectedThread&&ordinaryThreadConfig&&['thread/start','thread/resume'].includes(m.method)){
      m={...m,params:{...m.params,config:ordinaryThreadConfig(m.params?.config??{})}};
     }
    }
    if(back.readyState===WebSocket.OPEN)back.send(JSON.stringify(m));
    else if(queue.length<32)queue.push(m);else close();
   }catch{close();}
  });
  back.on('message',(bytes,binary)=>{
   let m;try{if(binary)throw Error();m=JSON.parse(bytes.toString());}catch{close();return;}
   try{
    if(m.method&&Object.hasOwn(m,'id')){
     const threadId=m.params?.threadId;
     if(typeof threadId==='string'&&isProtectedThread(threadId)){
      statistics.protectedRpcSuppressed++;return;
     }
     if(serverRequests.size>=64){close();return;}
     serverRequests.add(m.id);
    }
    sendFront(m);
   }catch{close();}
  });
  front.on('close',close);front.on('error',close);back.on('close',close);back.on('error',close);
 });
 await new Promise((resolve,reject)=>{server.once('error',reject);server.listen(port,'127.0.0.1',resolve);});
 return {port:server.address().port,statistics,async close(){
  for(const f of fronts)f.terminate();
  await new Promise(resolve=>wss.close(resolve));
  await new Promise(resolve=>server.close(resolve));
 }};
}
