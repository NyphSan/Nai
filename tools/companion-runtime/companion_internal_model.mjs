import {spawn} from 'node:child_process';

export function runInternalModelJson(python, script, payload, timeoutMs) {
  return new Promise(resolve=>{
    const child=spawn(python,['-X','utf8','-B',script],{stdio:['pipe','pipe','ignore'],windowsHide:true});
    let done=false,output='';
    const complete=result=>{if(done)return;done=true;clearTimeout(timer);resolve(result);};
    const timer=setTimeout(()=>{child.kill();complete({status:'unavailable',error_code:'model_timeout'});},timeoutMs);
    child.stdout.setEncoding('utf8');
    child.stdout.on('data',chunk=>{
      output+=chunk;
      if(output.length>20000){child.kill();complete({status:'unavailable',error_code:'output_limit'});}
    });
    child.on('error',()=>complete({status:'unavailable',error_code:'model_entry_unavailable'}));
    child.on('close',code=>{
      try{
        const value=JSON.parse(output);
        if(code!==0&&!value.status)throw Error('model_failed');
        complete(value);
      }catch{complete({status:'unavailable',error_code:'invalid_model_output'});}
    });
    child.stdin.on('error',()=>{});
    child.stdin.end(JSON.stringify(payload),'utf8');
  });
}
