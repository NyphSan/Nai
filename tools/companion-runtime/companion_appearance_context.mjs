import fs from 'node:fs';
import path from 'node:path';

export function personaAppearanceRoot(profile) {
  return path.join(profile,'persona','appearance');
}

export function readAppearanceSelection(profile) {
  const file=path.join(personaAppearanceRoot(profile),'state.json');
  try {
    const stat=fs.lstatSync(file);
    if(!stat.isFile()||stat.isSymbolicLink()||stat.size>32000||fs.realpathSync(file)!==file)return null;
    const state=JSON.parse(fs.readFileSync(file,'utf8'));
    if(state.schema!=='companion-appearance-v1'||!/^ast_[a-f0-9]{32}$/.test(state.current_asset_id??'')
      ||!Number.isSafeInteger(state.version)||state.version<1)return null;
    const assets=path.join(personaAppearanceRoot(profile),'assets');
    const original=['png','jpg','webp'].some(ext=>{
      const file=path.join(assets,`${state.current_asset_id}.${ext}`);
      try{return fs.realpathSync(file)===file&&fs.lstatSync(file).isFile();}catch{return false;}
    });
    return original?state:null;
  }catch{return null;}
}

const DIRECT=/(?:长什么样|长啥样|(?:你|奈)(?:当前|现在|的){0,2}(?:形象|样子|外貌|头像|发型|发色|头发|衣服|穿搭|立绘|肖像)|(?:你|奈).{0,7}(?:穿什么|什么颜色的头发)|画.{0,7}(?:你|奈)自己|自画像|what do you look like|your appearance)/iu;
const FOLLOWUP=/(?:头发|衣服|颜色|发型|穿搭|穿什么|配色|那一处|还能看出)/u;
export function relatedPersonaAppearance(root,text,recent=[]){
  if(typeof text!=='string'||!DIRECT.test(text)&&!(FOLLOWUP.test(text)&&recent.slice(-2).some(item=>DIRECT.test(item?.content??''))))return null;
  const parent=path.dirname(root);
  const profile=['group-routes','private-routes'].includes(path.basename(parent))?path.dirname(parent):root;
  const state=readAppearanceSelection(profile);
  if(!state)return null;
  const selected=state.owner_description??state.recognized_description;
  if(selected?.asset_id!==state.current_asset_id||selected?.version!==state.version||typeof selected?.text!=='string')
    return {version:state.version,asset_id:state.current_asset_id,status:'unreviewed'};
  return {version:state.version,asset_id:state.current_asset_id,status:selected.source==='owner_confirmed'?'owner_confirmed':'recognized',
    description:Array.from(selected.text).slice(0,500).join('')};
}
