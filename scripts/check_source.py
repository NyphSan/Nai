"""Offline syntax check; never start the companion or a model."""
from pathlib import Path
import ast,json,subprocess,sys
root=Path(__file__).resolve().parents[1]
errors=[];count=0
for p in root.rglob('*'):
 if not p.is_file() or any(x in {'.git','node_modules','.venv','local','outputs','__pycache__'} for x in p.relative_to(root).parts):continue
 try:
  if p.suffix=='.py':ast.parse(p.read_text(encoding='utf-8-sig'),filename=str(p));count+=1
  elif p.suffix=='.json':json.loads(p.read_text(encoding='utf-8-sig'));count+=1
  elif p.suffix in {'.js','.mjs'}:
   r=subprocess.run(['node','--check','--input-type=module'],input=p.read_text(encoding='utf-8-sig'),text=True,capture_output=True)
   if r.returncode:errors.append(str(p.relative_to(root))+': Node syntax failed')
   count+=1
 except (ValueError,SyntaxError,OSError) as exc:errors.append(str(p.relative_to(root))+': '+type(exc).__name__)
print(json.dumps({'files_checked':count,'errors':errors},ensure_ascii=False,indent=2))
sys.exit(bool(errors))
