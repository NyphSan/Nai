// Production-path entry prepared only; actual Desktop connection needs approval.
import fs from 'node:fs';
import path from 'node:path';
import {createHash} from 'node:crypto';
import {fileURLToPath} from 'node:url';
import {startSharedService} from './shared_service.mjs';

const project=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'../../..');
const profile=path.join(project,'outputs/2026-10-27-gpt-companion-roadmap/runtime-data');
const parent=path.join(profile,'qq-worker-state');
const [command,configPath]=process.argv.slice(2);
const output=value=>process.stdout.write(JSON.stringify(value)+'\n');
try{
 if(!['review','start','status','stop'].includes(command)||!configPath)throw Error('service_arguments_invalid');
 const file=path.resolve(configPath);
 if(fs.lstatSync(file).isSymbolicLink()||fs.realpathSync(file)!==file||fs.statSync(file).size>16384)throw Error('service_config_unverified');
 const config=JSON.parse(fs.readFileSync(file,'utf8'));
 if(Object.keys(config).some(k=>!['schema','cliPath','expectedCliSha256','stateDir'].includes(k))||config.schema!=='companion-shared-service-config-v1')throw Error('service_config_invalid');
 const state=path.resolve(config.stateDir);
 if(path.dirname(state)!==parent||!/^desktop-transport-[a-z0-9-]{1,80}$/.test(path.basename(state))||fs.realpathSync(parent)!==parent)throw Error('service_state_scope_refused');
 if(fs.existsSync(state)&&(fs.lstatSync(state).isSymbolicLink()||fs.realpathSync(state)!==state))throw Error('service_state_scope_refused');
 if(command==='review'){
  const hash=createHash('sha256').update(fs.readFileSync(config.cliPath)).digest('hex');
  if(hash!==config.expectedCliSha256?.toLowerCase())throw Error('shared_host_cli_hash_mismatch');
  output({status:'reviewed',state_directory_exists:fs.existsSync(state),desktop_modified:false,qq_started:false,model_started:false});
 }else if(command==='start'){
  const service=await startSharedService({...config,cwd:project,profileRoot:profile});
  output({status:'ready',state_directory:state,host_pid:service.hostPid,desktop_modified:false,qq_started:false});
  for(const signal of ['SIGINT','SIGTERM'])process.once(signal,()=>{void service.stop().catch(()=>{process.exitCode=1;});});
 }else{
  const descriptorFile=path.join(state,'service.json');
  if(!fs.existsSync(descriptorFile)){
   const stoppedFile=path.join(state,'stopped.json');
   if(!fs.existsSync(stoppedFile))throw Error('service_state_unknown');
   const stopped=JSON.parse(fs.readFileSync(stoppedFile,'utf8'));
   output({status:stopped.host_exited?'stopped':'unknown',reason:stopped.reason,cleanup_complete:stopped.failures?.length===0});
  }else{
   if(fs.lstatSync(descriptorFile).isSymbolicLink())throw Error('service_descriptor_unverified');
   const descriptor=JSON.parse(fs.readFileSync(descriptorFile,'utf8')),url=new URL(descriptor.control_url);
   if(url.protocol!=='http:'||url.hostname!=='127.0.0.1'||url.username||url.password||!url.port)throw Error('service_control_unverified');
   const headers={Authorization:'Bearer '+descriptor.control_token};
   const status=await fetch(new URL('/status',url),{headers,signal:AbortSignal.timeout(2000)});
   const actual=await status.json();
   if(!status.ok||actual.instance!==descriptor.instance||actual.pid!==descriptor.pid||actual.host_pid!==descriptor.host_pid)throw Error('service_owner_mismatch');
   if(command==='status')output({status:actual.ready?'ready':'stopping',host_alive:actual.host_alive,binding_revision:actual.binding_revision??'unknown'});
   else{
    const reply=await fetch(new URL('/stop',url),{method:'POST',headers,signal:AbortSignal.timeout(2000)});
    if(!reply.ok)throw Error('service_stop_unaccepted');await reply.text();
    output({status:'stop_requested',instance_verified:true});
   }
  }
 }
}catch(error){output({status:'refused',category:/^[a-z_]+$/.test(error.message)?error.message:'service_operation_failed'});process.exitCode=2;}
