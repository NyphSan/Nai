import fs from 'node:fs';
import path from 'node:path';

const MARKER='.companion-runtime-test-profile';

export function isolatedQqProfile(root) {
  if(process.env.COMPANION_ISOLATED_QQ==='1')return true;
  if(typeof root!=='string'||!root)return false;
  const routeParent=path.dirname(root);
  return fs.existsSync(path.join(root,MARKER))
    ||path.basename(routeParent)==='group-routes'&&fs.existsSync(path.join(path.dirname(routeParent),MARKER));
}
