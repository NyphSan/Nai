import { finalizeVisibleEpisode } from './companion_visible_delivery.mjs';

// At most one source-scoped archive CLI runs alongside a worker. Busy/failed
// work remains for the original controller's bounded idle maintenance pass.
export function createEpisodeFinalizer({root,sessionId,enabled,finalize=finalizeVisibleEpisode,maintain=null}={}){
  let active=null,abortController=null;
  function run(operation){
    if(enabled!==true||active)return Promise.resolve({status:'skipped'});
    const controller=new AbortController();abortController=controller;
    const current=Promise.resolve().then(()=>operation(controller.signal));
    active=current;
    current.catch(()=>{}).finally(()=>{if(active===current){active=null;abortController=null;}});
    return current;
  }
  function request(runId){
    if(typeof runId!=='string')return Promise.resolve({status:'skipped'});
    return run(signal=>finalize({root,sessionId,runId,signal}));
  }
  function requestMaintenance(){
    if(typeof maintain!=='function')return Promise.resolve({status:'skipped'});
    return run(signal=>maintain({root,sessionId,signal}));
  }
  async function drain(milliseconds=1000){
    const current=active;if(!current)return;
    let timer;await Promise.race([current,new Promise(resolve=>{timer=setTimeout(resolve,milliseconds);})]);clearTimeout(timer);
    if(active===current)abortController?.abort();
  }
  return {request,requestMaintenance,drain,get busy(){return active!==null;}};
}
