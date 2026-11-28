// Fixed original bridge entry. Detached stdio avoids inheriting a closing
// management pipe; readiness and account identity are checked separately.
import fs from 'node:fs';
import {spawn} from 'node:child_process';
const directory='C:/apps/Luma';
const entry=directory+'/index.mjs';
if(!fs.statSync(entry).isFile())throw Error('original_luma_entry_unavailable');
const child=spawn(process.execPath,[entry],{cwd:directory,windowsHide:true,detached:true,stdio:'ignore'});
await new Promise((resolve,reject)=>{child.once('spawn',resolve);child.once('error',reject);});
child.unref();
console.log(JSON.stringify({status:'started',pid:child.pid,receiver_ready:false,account_verified:false}));
