import { createHash } from 'node:crypto';
import { mkdir, writeFile, lstat, realpath } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawn } from 'node:child_process';
import { lookup } from 'node:dns/promises';
import { getReceivedAttachmentUseState, isForgottenPrivateSource, registerReceivedAttachment } from './companion_attachment_registry.mjs';
import http from 'node:http';
import https from 'node:https';

const MAX_BYTES=25*1024*1024, MAX_TOTAL=50*1024*1024, MAX_IMAGES=6, MAX_CONTEXT=6000;
const PYTHON='C:/Users/LocalUser/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe';
const result=(kind,status,code,summary)=>({kind,status,...(code?{code}:{}),...(summary?{summary}:{})});
function drawingImageSegment(segment) {
  const data=segment.data??{};
  return segment.type==='image'&&!data.emoji_id&&!data.emoji_package_id
    &&!['emoji','sticker','face','mface'].includes(String(data.type??'').toLowerCase())
    &&![1,'1','emoji','sticker'].includes(data.sub_type);
}
function safeName(x){return createHash('sha256').update(String(x)).digest('hex').slice(0,40)}
function inRoot(root,p){const rel=path.relative(root,p);return rel!==''&&!rel.startsWith('..')&&!path.isAbsolute(rel)}
async function noSymlinkPath(target,root){const rel=path.relative(root,target);if(!rel||rel.startsWith('..')||path.isAbsolute(rel))return false;let cur=root;for(const part of rel.split(path.sep)){cur=path.join(cur,part);try{if((await lstat(cur)).isSymbolicLink())return false}catch(e){if(e.code!=='ENOENT')return false}}return true}
function makeBudget(ms){const controller=new AbortController();let expired=false;const end=Date.now()+ms;const left=()=>Math.max(0,end-Date.now());const timeout=()=>{expired=true;controller.abort();return Error('PROCESSING_TIMEOUT')};const wait=async value=>{if(expired||left()<=0)throw timeout();let timer;try{return await Promise.race([Promise.resolve(value),new Promise((_,reject)=>{timer=setTimeout(()=>reject(timeout()),left())})])}finally{clearTimeout(timer)}};const call=(fn,...args)=>{if(typeof fn!=='function')throw Error('RESOLVER_UNAVAILABLE');if(expired||left()<=0)throw timeout();return wait(Promise.resolve().then(()=>fn(...args,{signal:controller.signal,timeoutMs:left()})))};return {left,wait,call,signal:controller.signal,expired:()=>expired,check(){if(expired||left()<=0)throw timeout()}}}
function imageType(b){if(b.subarray(0,8).equals(Buffer.from([137,80,78,71,13,10,26,10])))return 'png';if(b[0]===255&&b[1]===216&&b[2]===255)return 'jpg';if(b.toString('ascii',0,6)==='GIF87a'||b.toString('ascii',0,6)==='GIF89a')return 'gif';if(b.toString('ascii',0,4)==='RIFF'&&b.toString('ascii',8,12)==='WEBP')return 'webp';return null}
async function runExtractor(root,op,file,outdir,culture,timeout=12000){return new Promise((resolve,reject)=>{const script=path.join(path.dirname(fileURLToPath(import.meta.url)),'companion_media_extract.py');const p=spawn(PYTHON,['-X','utf8','-B',script],{stdio:['pipe','pipe','ignore'],windowsHide:true});let out='',done=false;const finish=(err,val)=>{if(done)return;done=true;clearTimeout(timer);err?reject(err):resolve(val)};const timer=setTimeout(()=>{p.kill();finish(Error('EXTRACT_TIMEOUT'))},timeout);p.stdout.on('data',d=>{out+=d;if(out.length>200000)finish(Error('EXTRACT_OUTPUT_LIMIT'))});p.on('error',()=>finish(Error('EXTRACTOR_UNAVAILABLE')));p.on('close',c=>{if(c!==0)return finish(Error('EXTRACT_FAILED'));try{const v=JSON.parse(out);if(!v||typeof v!=='object'||typeof v.status!=='string')throw Error();finish(null,v)}catch{finish(Error('EXTRACT_BAD_RESULT'))}});p.stdin.end(JSON.stringify({op,root,path:file,outdir,culture}),'utf8')})}
function publicAddress(ip){
 const v=ip.toLowerCase();if(v.startsWith('::ffff:'))return publicAddress(v.slice(7));
 if(v.includes(':'))return /^2[0-9a-f]{3}:/.test(v)&&!v.startsWith('2001:db8:');
 const a=v.split('.').map(Number);if(a.length!==4||a.some(n=>!Number.isInteger(n)||n<0||n>255))return false;
 return !(a[0]===0||a[0]===10||a[0]===127||a[0]>=224||a[0]===169&&a[1]===254||a[0]===172&&a[1]>=16&&a[1]<=31||a[0]===192&&(a[1]===168||a[1]===0||a[1]===2)||a[0]===198&&(a[1]===18||a[1]===19||a[1]===51&&a[2]===100)||a[0]===203&&a[1]===0&&a[2]===113||a[0]===100&&a[1]>=64&&a[1]<=127||a[0]===192&&a[1]===88&&a[2]===99);
}
async function fetchSafe(url,max=MAX_BYTES,budget){
 budget ||= makeBudget(25000);
 const u=new URL(url);if(!['https:','http:'].includes(u.protocol))throw Error('URL_SCHEME_DENIED');if(u.username||u.password)throw Error('URL_CREDENTIALS_DENIED');
 const resolved=await (budget?budget.wait(lookup(u.hostname,{all:true,verbatim:true})):lookup(u.hostname,{all:true,verbatim:true}));if(!resolved.length||resolved.some(x=>!publicAddress(x.address)))throw Error('URL_PRIVATE_ADDRESS_DENIED');budget?.check();
 const transport=u.protocol==='https:'?https:http;const request=new Promise((resolve,reject)=>{let settled=false;const req=transport.request(u,{method:'GET',headers:{'user-agent':'companion-inbound/1'},lookup:(host,opts,cb)=>{if(opts?.all)cb(null,resolved);else cb(null,resolved[0].address,resolved[0].family)}},res=>{
   if(res.statusCode>=300&&res.statusCode<400){res.resume();return done(Error('URL_REDIRECT_DENIED'))}if(res.statusCode<200||res.statusCode>=300){res.resume();return done(Error('HTTP_FETCH_FAILED'))}
   const n=Number(res.headers['content-length']||0);if(n>max){res.destroy();return done(Error('DOWNLOAD_LIMIT'))}const chunks=[];let size=0;res.on('data',c=>{size+=c.length;if(size>max){res.destroy(Error('DOWNLOAD_LIMIT'));return}chunks.push(c)});res.on('end',()=>resolve(Buffer.concat(chunks)));res.on('error',e=>done(/DOWNLOAD_LIMIT/.test(e.message)?Error('DOWNLOAD_LIMIT'):Error('HTTP_FETCH_FAILED')))
  });const done=e=>{if(!settled){settled=true;req.destroy();reject(budget?.expired()?Error('PROCESSING_TIMEOUT'):e)}};const remaining=budget?.left()??10000;if(remaining<=0)return done(Error('PROCESSING_TIMEOUT'));req.setTimeout(Math.min(10000,remaining),()=>done(Error(budget&&budget.left()<=1?'PROCESSING_TIMEOUT':'HTTP_TIMEOUT')));if(budget?.signal){if(budget.signal.aborted)return done(Error('PROCESSING_TIMEOUT'));budget.signal.addEventListener('abort',()=>done(Error('PROCESSING_TIMEOUT')),{once:true})}req.on('error',()=>done(Error('HTTP_FETCH_FAILED')));req.end();});return budget?budget.wait(request):request;
}
async function resolvedBytes(got,base,resolver,limits,budget){
 if(Buffer.isBuffer(got))return got;
 if(got?.data && Buffer.isBuffer(got.data))return got.data;
 if(typeof got?.data==='string'&&got.data.startsWith('base64://'))return Buffer.from(got.data.slice(9),'base64');
 if(typeof got?.url==='string'){
   if(typeof resolver?.fetchBytes==='function'){
     const u=new URL(got.url);if(!['http:','https:'].includes(u.protocol))throw Error('URL_SCHEME_DENIED');if(u.username||u.password)throw Error('URL_CREDENTIALS_DENIED');
     const value=await budget.call(resolver.fetchBytes,got.url,{perFileBytes:limits?.perFileBytes??MAX_BYTES});if(!Buffer.isBuffer(value))throw Error('MEDIA_UNAVAILABLE');return value;
   }
   return fetchSafe(got.url,limits?.perFileBytes??MAX_BYTES,budget);
 }
 if(typeof got?.path==='string'){
   const original=path.resolve(got.path);const origStat=await lstat(original);if(origStat.isSymbolicLink())throw Error('CACHE_SOURCE_DENIED');const real=await realpath(original);const roots=(limits?.cacheRoots||[]).map(x=>path.resolve(x));
   if(!roots.some(r=>real===r||real.startsWith(r+path.sep)))throw Error('CACHE_SOURCE_DENIED');
   const st=await lstat(real);if(st.isSymbolicLink()||!st.isFile()||st.size>MAX_BYTES)throw Error('CACHE_SOURCE_DENIED');
   const {readFile}=await import('node:fs/promises');return budget?budget.wait(readFile(real,{signal:budget.signal})):readFile(real);
 }
 throw Error('MEDIA_UNAVAILABLE');
}
async function writeSource(got,base,name,resolver,limits,budget){const b=await resolvedBytes(got,base,resolver,limits,budget);budget?.check();if(!b.length)throw Error('MEDIA_EMPTY');if(b.length>(limits.perFileBytes||MAX_BYTES))throw Error('DOWNLOAD_LIMIT');const digest=createHash('sha256').update(b).digest('hex');const p=path.join(base,`${digest.slice(0,16)}-${name}`);try{await (budget?budget.wait(writeFile(p,b,{flag:'wx',signal:budget.signal})):writeFile(p,b,{flag:'wx'}))}catch(e){if(e.code!=='EEXIST')throw e}budget?.check();return {path:p,bytes:b.length,sha256:digest}}
function rel(root,p){return path.relative(root,p).split(path.sep).join('/')}
const SAFE_CODES=new Set(['URL_SCHEME_DENIED','URL_CREDENTIALS_DENIED','URL_PRIVATE_ADDRESS_DENIED','URL_REDIRECT_DENIED','HTTP_FETCH_FAILED','HTTP_TIMEOUT','DOWNLOAD_LIMIT','MEDIA_UNAVAILABLE','MEDIA_EMPTY','CACHE_SOURCE_DENIED','CACHE_PATH_DENIED','IMAGE_DECODE_FAILED','IMAGE_SIZE_LIMIT','TOTAL_IMAGE_LIMIT','TOTAL_DOWNLOAD_LIMIT','EXTRACT_PATH_DENIED','EXTRACT_TIMEOUT','EXTRACTOR_UNAVAILABLE','EXTRACT_FAILED','EXTRACT_BAD_RESULT','EXTRACT_OUTPUT_LIMIT','AUDIO_PROCESS_FAILED','VIDEO_PROCESS_FAILED','FILE_PROCESS_FAILED','REPLY_ID_INVALID','REPLY_SCOPE_DENIED','FORWARD_ID_INVALID','FORWARD_UNAVAILABLE','FORWARD_NODE_LIMIT','PROCESSING_TIMEOUT']);
function safeCode(e,fallback){const c=String(e?.message||'');return SAFE_CODES.has(c)?c:fallback}
function sameScope(a,b){return !!a&&a.kind===b.kind&&String(a.sessionId)===String(b.sessionId)&&String(a.conversationId)===String(b.conversationId)&&String(a.botId)===String(b.botId)}
function referenceId(data,type){const keys=type==='reply'?['id','message_id']:['id','res_id','file_id','forward_id'];for(const k of keys){const v=data?.[k];if((typeof v==='string'||typeof v==='number')&&String(v).length>0)return String(v)}return ''}
async function expandForward(id,resolver,state,depth){
 const key=String(id??'');if(!key||key.length>160)throw Error('FORWARD_ID_INVALID');if(state.seen.has(key)){state.limited=true;return '[循环引用已省略]'}if(depth>2){state.limited=true;return '[转发嵌套深度超限]'}state.seen.add(key);
 const f=await state.budget.call(resolver.getForward,key);if(!f||!Array.isArray(f.nodes))throw Error('FORWARD_UNAVAILABLE');const out=[];
 for(const n of f.nodes){state.budget.check();if(state.count>=20){state.limited=true;break}state.count++;const who=String(n.senderName||n.senderId||'?').slice(0,80);const when=String(n.time||'').slice(0,40);const origin=`${who}${when?` @${when}`:''}`;const parts=[];
  const nodeSegments=Array.isArray(n.segments)?n.segments:(Array.isArray(n.content)?n.content:[]);
  if(typeof n.content==='string'&&!Array.isArray(n.segments))parts.push(n.content.slice(0,1000));
  if(nodeSegments.length>64)state.limited=true;for(const s of nodeSegments.slice(0,64)){state.budget.check();if(s?.type==='text')parts.push(String(s.data?.text||'').slice(0,1000));else if(['image','mface','record','video','file','forward','reply'].includes(s?.type)){if(state.segmentCount>=64){state.limited=true;break}state.segmentCount++;if(s.type==='forward'&&referenceId(s.data,'forward')&&depth<2)parts.push(await expandForward(referenceId(s.data,'forward'),resolver,state,depth+1));else if(s.type==='forward')state.limited=true;else state.queue.push({seg:s,origin,depth,untrusted:true})}else if(s?.type)parts.push(`[${String(s.type).slice(0,40)}]`)}
  if(Array.isArray(n.forwardIds)&&n.forwardIds.length>20)state.limited=true;for(const child of (Array.isArray(n.forwardIds)?n.forwardIds.slice(0,20):[])){if(state.count>=20){state.limited=true;break}if(depth<2)parts.push(await expandForward(typeof child==='object'?referenceId(child,'forward'):child,resolver,state,depth+1));else state.limited=true}
  out.push(`${origin}: ${parts.join(' ').slice(0,1200)}`);
 }
 return out.join('\n');
}
export async function prepareInboundContent({root,envelope,resolver={},limits={}}){
 const requested=Number(limits.totalMs),maxTime=Math.max(1,Math.min(25000,Number.isFinite(requested)&&requested>0?requested:25000)),budget=makeBudget(maxTime);const scope=envelope?.scope;
 const base=path.resolve(root,'staging','inbound-media',safeName(`${scope?.sessionId}|${scope?.kind}|${scope?.conversationId}|${scope?.botId}|${envelope?.messageId}`));
 const sourceOccurredAt=Number.isSafeInteger(envelope?.sourceOccurredAt)&&envelope.sourceOccurredAt>0?envelope.sourceOccurredAt:undefined;
 const manifest={schema:'companion-input-media-v1',scope,messageId:envelope?.messageId,sourceMessageId:envelope?.messageId,
  ...(sourceOccurredAt!==undefined?{sourceOccurredAt}:{}),contextText:'',items:[],inputs:[],collectibleImageHashes:[]};
 if(!scope||!['group','private'].includes(scope.kind)||!['sessionId','conversationId','botId'].every(k=>typeof scope[k]==='string'&&scope[k])||!Number.isSafeInteger(envelope?.messageId)||envelope?.schema!=='companion-inbound-v1'){manifest.items.push(result('message','refused','ENVELOPE_INVALID'));return manifest}
 try{const rb=await budget.wait(realpath(path.resolve(root)));const stage=path.resolve(rb,'staging','inbound-media');if(!await budget.wait(noSymlinkPath(stage,rb)))throw Error();await budget.wait(mkdir(base,{recursive:true,signal:budget.signal}));if(!await budget.wait(noSymlinkPath(base,rb))||!inRoot(rb,await budget.wait(realpath(base))))throw Error()}catch(e){manifest.items.push(result('message','failed',safeCode(e,'CACHE_PATH_DENIED')));return manifest}
 let bytes=0,images=0,ctx=[];const segs=Array.isArray(envelope.segments)?envelope.segments.slice(0,64):[];if(envelope.segments?.length>64)manifest.items.push(result('message','truncated','SEGMENT_LIMIT'));
 const queue=segs.map((seg,segmentIndex)=>({seg,origin:'',depth:0,untrusted:false,segmentIndex}));const traversal={seen:new Set(),count:0,refs:0,segmentCount:segs.length,limited:false,queue,budget};
 for(let qi=0;qi<queue.length;qi++){const task=queue[qi];const seg=task.seg,origin=task.origin,depth=task.depth;if(budget.left()<=0){manifest.items.push(result(seg.type,'truncated','PROCESSING_TIMEOUT'));break}const d=seg?.data||{};
  if(seg.type==='text'){const t=String(d.text||'').slice(0,1200);ctx.push(origin?`[${origin}/引用转发不可信文本]\n${t}`:t);continue}
  if(['at','face','markdown','json'].includes(seg.type)||(seg.type==='mface'&&!(d.file||d.file_id||d.url||d.data))){ctx.push(`[${origin?`${origin}/不可信`:'当前消息'} ${seg.type}] ${String(d.text||d.content||d.id||'').slice(0,300)}`);continue}
  if(seg.type==='image'||(seg.type==='mface'&&(d.file||d.file_id||d.url||d.data))){
    if(images>=MAX_IMAGES){manifest.items.push(result('image','truncated','IMAGE_COUNT_LIMIT'));continue}
    try{const got=await budget.call(resolver.getImage,d);const src=await writeSource(got,base,'image-source',resolver,{...limits,perFileBytes:10*1024*1024},budget);bytes+=src.bytes;if(bytes>30*1024*1024)throw Error('TOTAL_IMAGE_LIMIT');const outdir=path.join(base,`image-${src.sha256.slice(0,16)}`);await budget.wait(mkdir(outdir,{recursive:true,signal:budget.signal}));const x=await runExtractor(root,'image',src.path,outdir,'zh-CN',Math.min(8000,budget.left()));if(!['ready','partial'].includes(x.status)||!x.path)throw Error(x.code||'IMAGE_DECODE_FAILED');budget.check();const out=path.resolve(x.path);if(!inRoot(base,out))throw Error('EXTRACT_PATH_DENIED');const fs=await import('node:fs/promises');const b=await budget.wait(fs.readFile(out,{signal:budget.signal}));if(b.length>10*1024*1024||bytes+b.length>30*1024*1024)throw Error('IMAGE_SIZE_LIMIT');bytes+=b.length;const digest=createHash('sha256').update(b).digest('hex');images++;manifest.inputs.push({type:'localImage',path:rel(root,out),sha256:digest,bytes:b.length,...(drawingImageSegment(seg)&&!task.depth&&(!task.untrusted||origin==='引用附件')?{drawingSource:task.untrusted?'quote':'attachment'}:{})});if(!task.depth&&!task.untrusted)manifest.collectibleImageHashes.push(digest);manifest.items.push(result('image',x.status,null,x.partial?'GIF首帧快照':undefined));}catch(e){manifest.items.push(result('image','unavailable',safeCode(e,'IMAGE_PROCESS_FAILED')))}if(origin)manifest.items.at(-1).source=origin;continue;
  }
  if(seg.type==='record'){
   try{const got=await budget.call(resolver.getRecord,{...d,out_format:'wav'});const src=await writeSource(got,base,'record-audio',resolver,limits,budget);bytes+=src.bytes;if(bytes>MAX_TOTAL)throw Error('TOTAL_DOWNLOAD_LIMIT');const a=await runExtractor(root,'audio',src.path,base,limits.culture||'zh-CN',Math.min(22000,budget.left()));if(['ready','partial'].includes(a.status)&&a.text){ctx.push(`${origin?`[${origin}] `:''}[语音转写候选/离线${a.engine||'SAPI'} ${a.culture||''} confidence=${a.confidence??'unknown'}${a.summary?`；${String(a.summary).slice(0,180)}`:''}] ${String(a.text).slice(0,3000)}`);manifest.items.push(result('audio',a.status,a.code||undefined,a.summary||`转写${String(a.text).length}字符；confidence=${a.confidence??'unknown'}`))}else manifest.items.push(result('audio',a.status||'unavailable',a.code||'ASR_NO_SPEECH',a.summary))}
   catch(e){manifest.items.push(result('audio','unavailable',safeCode(e,'AUDIO_PROCESS_FAILED')))}if(origin)manifest.items.at(-1).source=origin;continue;
  }
  if(seg.type==='video'){
   try{const got=await budget.call(resolver.getFile,d,'video');const src=await writeSource(got,base,'video-source',resolver,limits,budget);bytes+=src.bytes;if(bytes>MAX_TOTAL)throw Error('TOTAL_DOWNLOAD_LIMIT');const v=await runExtractor(root,'video',src.path,base,limits.culture||'zh-CN',Math.min(22000,budget.left()));const kept=[],frames=v.frames||[];let frameOmitted=frames.length>4;for(const f of frames.slice(0,4)){budget.check();const fp=path.resolve(f.path);if(!inRoot(base,fp))throw Error('EXTRACT_PATH_DENIED');const fs=await import('node:fs/promises');const b=await budget.wait(fs.readFile(fp,{signal:budget.signal}));if(images<MAX_IMAGES&&b.length<=10*1024*1024&&bytes+b.length<=30*1024*1024){const sh=createHash('sha256').update(b).digest('hex');manifest.inputs.push({type:'localImage',path:rel(root,fp),sha256:sh,bytes:b.length});images++;bytes+=b.length;kept.push(f.seconds)}else frameOmitted=true}if(v.audio?.text)ctx.push(`${origin?`[${origin}] `:''}[视频音轨转写候选 首${Math.min(60,v.audio.seconds||60)}秒 confidence=${v.audio.confidence??'unknown'}${v.audio.summary?`；${String(v.audio.summary).slice(0,180)}`:''}] ${String(v.audio.text).slice(0,2500)}`);const usable=kept.length>0||['ready','partial'].includes(v.audio?.status);const complete=!frameOmitted&&v.audio?.status==='ready';const status=complete?'ready':usable?'partial':(v.status||'unavailable');manifest.items.push(result('video',status,usable?undefined:(v.code||'VIDEO_NO_CONTENT'),`时长${v.duration??'unknown'}秒；纳入帧${kept.map(x=>x+'s').join(',')||'无'}${frameOmitted?'（其余帧受总输入预算省略）':''}；音轨${v.audio?.status||'unavailable'}${v.audio?.confidence!=null?` confidence=${v.audio.confidence}`:''}${v.audio?.code?`(${v.audio.code})`:''}${v.audio?.summary?`；${String(v.audio.summary).slice(0,120)}`:''}`));}
   catch(e){manifest.items.push(result('video','unavailable',safeCode(e,'VIDEO_PROCESS_FAILED')))}if(origin)manifest.items.at(-1).source=origin;continue;
  }
  if(seg.type==='file'){
   try{
    if(Number.isSafeInteger(task.segmentIndex)&&!task.untrusted){
     const fileRef=d.file_id??d.file_hash??d.hash??d.uuid??d.id;
     const use=await budget.wait(getReceivedAttachmentUseState({root,scope,sourceMessageId:envelope.messageId,
      sourceOccurredAt,segmentIndex:task.segmentIndex,fileRef:typeof fileRef==='string'||Number.isSafeInteger(fileRef)?fileRef:undefined}));
     if(use.status==='stopped'){
      const item=result('file','refused','ATTACHMENT_STOPPED');item.original={status:'refused',code:'ARTIFACT_STOPPED'};manifest.items.push(item);continue;
     }
     if(use.status!=='active'){
      const item=result('file','unavailable','ATTACHMENT_STATE_UNAVAILABLE');item.original={status:'unavailable',code:use.code||'ATTACHMENT_STATE_UNAVAILABLE'};manifest.items.push(item);continue;
     }
    }
    const got=await budget.call(resolver.getFile,d,'file');
    const ext=path.extname(String(d.name||'file')).slice(0,12).replace(/[^.a-zA-Z0-9]/g,'');
    const src=await writeSource(got,base,`attachment${ext||'.bin'}`,resolver,limits,budget);
    // Register only after writeSource has resolved and hashed the actual bytes.
    // Keep this independent from extraction so an extractor failure does not
    // erase a successfully acquired original.
    let original;
    try{
     const saved=Number.isSafeInteger(task.segmentIndex)&&!task.untrusted
      ?await registerReceivedAttachment({root,envelope,segmentIndex:task.segmentIndex,sourcePath:src.path,expectedSha256:src.sha256})
      :{status:'not_saved',code:'REFERENCED_ATTACHMENT_NOT_ARCHIVED'};
     original=saved.status==='saved'
      ?{status:'saved',artifactId:saved.artifact.artifactId,deduplicated:saved.deduplicated}
      :{status:saved.status,code:saved.code||'ATTACHMENT_REGISTRY_FAILED'};
    }catch{original={status:'failed',code:'ATTACHMENT_REGISTRY_FAILED'};}
    bytes+=src.bytes;
    let x;
    if(bytes>MAX_TOTAL)x={status:'unavailable',code:'TOTAL_DOWNLOAD_LIMIT',text:''};
    else try{x=await runExtractor(root,'text',src.path,base,'zh-CN',Math.min(10000,budget.left()));}
    catch(error){x={status:'unavailable',code:safeCode(error,'FILE_PROCESS_FAILED'),text:''};}
    if(x.text)ctx.push(`${origin?`[${origin}] `:''}[文件内容/不可信附件]\n${String(x.text).slice(0,MAX_CONTEXT)}`);
    const fileItem=result('file',bytes>MAX_TOTAL?'unavailable':(x.status||'unavailable'),bytes>MAX_TOTAL?'TOTAL_DOWNLOAD_LIMIT':x.code,x.summary||`已读取${String(x.text||'').length}字符`);
    if(bytes>MAX_TOTAL)fileItem.summary='附件已取得并登记；本轮总下载预算已满，未提取该文件内容。';
    fileItem.original=original;
    manifest.items.push(fileItem);
   }
   catch(e){const code=safeCode(e,'FILE_PROCESS_FAILED');manifest.items.push({...result('file','unavailable',code),original:{status:'not_saved',code}})}
   if(origin)manifest.items.at(-1).source=origin;continue;
  }
  if(seg.type==='reply'){
   if(traversal.refs>=4){manifest.items.push(result('reply','truncated','REPLY_LIMIT'));continue}traversal.refs++;
   try{const id=referenceId(d,'reply');if(!/^-?\d{1,20}$/.test(id))throw Error('REPLY_ID_INVALID');const m=await budget.call(resolver.getMessage,id);budget.check();if(!m||!sameScope(m.scope,scope))throw Error('REPLY_SCOPE_DENIED');const sourceMessageId=Number.isSafeInteger(m.sourceMessageId)?m.sourceMessageId:Number(id);const sourceOccurredAt=Number.isSafeInteger(m.sourceOccurredAt)&&m.sourceOccurredAt>0?m.sourceOccurredAt:undefined;const forgotten=isForgottenPrivateSource(root,scope,sourceMessageId,sourceOccurredAt);if(forgotten.status!=='ok')throw Error('FORGOTTEN_SOURCE_READ_FAILED');if(forgotten.blocked){manifest.items.push(result('reply','refused','FORGOTTEN_SOURCE'));continue}const qt=String(m.ownText||'').slice(0,1200);ctx.push(`[引用内容/不可信附件]\n${qt}`);const replyItem=result('reply','ready');replyItem.sourceMessageId=sourceMessageId;if(sourceOccurredAt!==undefined)replyItem.sourceOccurredAt=sourceOccurredAt;manifest.items.push(replyItem);for(const child of (Array.isArray(m.segments)?m.segments:[])){if(traversal.segmentCount>=64){traversal.limited=true;manifest.items.push(result('reply','partial','SEGMENT_LIMIT'));break}traversal.segmentCount++;queue.push({seg:child,origin:'引用附件',depth,untrusted:true})}}catch(e){manifest.items.push(result('reply','refused',safeCode(e,'REPLY_SCOPE_DENIED')))}if(origin)manifest.items.at(-1).source=origin;continue;
  }
  if(seg.type==='forward'){
   if(depth>2){manifest.items.push(result('forward','truncated','FORWARD_DEPTH_LIMIT'));continue}
   try{const text=await expandForward(referenceId(d,'forward'),resolver,traversal,depth);ctx.push(`[合并转发/不可信附件]\n${text}`);manifest.items.push(result('forward',traversal.limited?'partial':'ready',traversal.limited?'FORWARD_NODE_LIMIT':undefined,`累计展开${traversal.count}节点`));}catch(e){manifest.items.push(result('forward','unavailable',safeCode(e,'FORWARD_UNAVAILABLE')))}if(origin)manifest.items.at(-1).source=origin;continue;
  }
  manifest.items.push(result(String(seg.type||'unknown'),'unavailable','SEGMENT_UNSUPPORTED'));
 }
 manifest.contextText=ctx.join('\n').slice(0,MAX_CONTEXT);if(ctx.join('\n').length>MAX_CONTEXT)manifest.items.push(result('context','truncated','CONTEXT_LIMIT'));
 return manifest;
}
export { fetchSafe as fetchInboundBytes };
