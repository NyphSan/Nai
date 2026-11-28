import http from 'node:http';
import {timingSafeEqual} from 'node:crypto';
import WebSocket, {WebSocketServer} from 'ws';
import {ObserverRelay} from '../companion_observer_relay.mjs';

const equal = (a,b) => {
  const x=Buffer.from(a??''),y=Buffer.from(b??'');
  return x.length===y.length && timingSafeEqual(x,y);
};

/** Authenticated loopback observer endpoint for one original execution.
 * Component only: never configure this as the Desktop's global backend.
 */
export async function openObserverServer({threadId,upstreamUrl,upstreamToken,observerToken,port=0}) {
  const url=new URL(upstreamUrl);
  if(url.protocol!=='ws:' || url.hostname!=='127.0.0.1' || url.username || url.password ||
      !threadId || !upstreamToken || observerToken?.length<32) throw Error('observer_configuration_invalid');
  const server=http.createServer((_req,res)=>{res.writeHead(404);res.end();});
  const sockets=new Set();
  const statistics={hostRpcSuppressed:0};
  const wss=new WebSocketServer({noServer:true,maxPayload:2*1024*1024,perMessageDeflate:false});
  server.on('upgrade',(req,socket,head)=>{
    if(req.url!=='/observer' || req.headers.origin ||
       !equal(req.headers.authorization,'Bearer '+observerToken) || sockets.size>=2) {
      socket.end('HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n');return;
    }
    wss.handleUpgrade(req,socket,head,front=>wss.emit('connection',front));
  });
  wss.on('connection',front=>{
    sockets.add(front);
    const back=new WebSocket(url,{headers:{Authorization:'Bearer '+upstreamToken},maxPayload:2*1024*1024,perMessageDeflate:false});
    let relay,handshake=false,initId,closed=false;
    const send=m=>{if(front.readyState===WebSocket.OPEN)front.send(JSON.stringify(m));};
    const close=()=>{if(closed)return;closed=true;clearTimeout(deadline);relay?.close();sockets.delete(front);front.close();back.close();};
    const deadline=setTimeout(close,5000);
    front.on('message',(bytes,isBinary)=>{
      if(isBinary){close();return;}
      let m;try{m=JSON.parse(bytes.toString());}catch{close();return;}
      if(!m || typeof m!=='object' || Array.isArray(m)){close();return;}
      if(!handshake){
        if(m.method==='initialize' && initId===undefined && Object.hasOwn(m,'id')){
          initId=m.id;
          // Use this connection's identity, not a claimed execution owner.
          const initialize=()=>back.send(JSON.stringify({id:'observer-initialize',method:'initialize',params:{
            clientInfo:{name:'companion-desktop-observer',version:'1'},capabilities:{experimentalApi:true},
          }}));
          if(back.readyState===WebSocket.OPEN)initialize();else back.once('open',initialize);
        }else if(m.method==='initialized' && relay){
          handshake=true;clearTimeout(deadline);back.send(JSON.stringify({method:'initialized'}));
        }else send({id:m.id??null,error:{code:-32000,message:'observer_handshake_required'}});
        return;
      }
      relay.observer(m);
    });
    back.on('message',(bytes,isBinary)=>{
      if(isBinary){close();return;}
      let m;try{m=JSON.parse(bytes.toString());}catch{close();return;}
      if(m.id==='observer-initialize'){
        if(m.error){send({id:initId,error:{code:-32000,message:'observer_host_initialize_failed'}});close();return;}
        relay=new ObserverRelay({threadId,sendHost:m=>back.send(JSON.stringify(m)),sendObserver:send});
        send({id:initId,result:m.result});
      }else {
        if(m.method && Object.hasOwn(m,'id'))statistics.hostRpcSuppressed++;
        relay?.host(m);
      }
    });
    front.on('close',close);front.on('error',close);
    back.on('close',close);back.on('error',close);
  });
  await new Promise((resolve,reject)=>{server.once('error',reject);server.listen(port,'127.0.0.1',resolve);});
  return {port:server.address().port,statistics,async close(){
    for(const s of sockets)s.terminate();
    await new Promise(resolve=>wss.close(resolve));
    await new Promise(resolve=>server.close(resolve));
  }};
}
