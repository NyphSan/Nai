import fs from 'node:fs';
import path from 'node:path';
import { inboundManifestRelativePath } from './companion_qq_history.mjs';

// Only the current turn's verified image snapshots can become collection inputs.
export function bindStickerCollection(root, envelope, mediaFile, save) {
  if (!mediaFile) return null;
  try {
    if (mediaFile !== inboundManifestRelativePath(envelope)) return null;
    const manifestPath=path.resolve(root,mediaFile);
    const stat=fs.lstatSync(manifestPath);
    if (!stat.isFile() || stat.size > 65536 || fs.realpathSync(manifestPath)!==manifestPath) return null;
    const data=JSON.parse(fs.readFileSync(manifestPath,'utf8'));
    const scope=envelope.scope;
    if (data.schema!=='companion-input-media-v1' || data.messageId!==envelope.messageId
        || !['sessionId','kind','conversationId','botId'].every(key=>data.scope?.[key]===scope[key])) return null;
    const eligible=new Set(Array.isArray(data.collectibleImageHashes)?data.collectibleImageHashes.slice(0,6):[]);
    const images=new Map();
    for (const [index,input] of (Array.isArray(data.inputs)?data.inputs.slice(0,6):[]).entries()) {
      if(input?.type!=='localImage'||!/^[a-f0-9]{64}$/.test(input.sha256??'')||!eligible.has(input.sha256)) continue;
      const stem=path.posix.join(path.posix.dirname(mediaFile),`native-${input.sha256}`);
      if(input.path!==`${stem}.png`&&input.path!==`${stem}.jpg`) continue;
      if(!Number.isSafeInteger(input.bytes)||input.bytes<1||input.bytes>4*1024*1024) continue;
      images.set(`img-${index+1}`,input);
    }
    if (!images.size) return null;
    return {
      choices:[...images.keys()].map(image_ref=>({image_ref,image_number:Number(image_ref.slice(4))})),
      collect({image_ref,label,reason}) {
        const input=images.get(image_ref);
        if(!input) return {status:'refused',reason:'image_not_in_turn'};
        return save(root,scope.sessionId,{sourcePath:path.resolve(root,input.path),sha256:input.sha256,label,reason});
      },
    };
  } catch {
    return null;
  }
}
