"""Fixed primary-owner to original local admin repair service bridge; no commands."""
import json
from pathlib import Path
import sys
from urllib.request import Request,urlopen

PROJECT=Path(__file__).resolve().parents[2]
PROFILE=PROJECT/'outputs/2026-10-27-gpt-companion-roadmap/runtime-data'
sys.path.insert(0,str(PROJECT/'plugins/gptniang-core'))

def dispatch(value):
    if not isinstance(value,dict) or set(value)!={'root','sessionId','peerId','botId','payload'}:
        raise ValueError('repair_binding_invalid')
    root=Path(value['root']).resolve(strict=True)
    if root!=PROFILE.resolve(strict=True):raise ValueError('repair_owner_route_required')
    config=json.loads((root/'qq-private.json').read_text(encoding='utf-8'))
    if config.get('enabled') is not True or any(config.get(key)!=value[field] for key,field in [('thread_id','sessionId'),('master_qq','peerId'),('bot_qq','botId')]):
        raise ValueError('repair_owner_route_required')
    payload=value['payload']
    if not isinstance(payload,dict) or payload.get('action') not in {'submit','get'}:
        raise ValueError('repair_action_invalid')
    if payload['action']=='submit':
        if set(payload)!={'action','summary','sourceMessageId','linkedRun'}:raise ValueError('repair_payload_invalid')
    elif set(payload)!={'action','ticket_id'}:raise ValueError('repair_payload_invalid')
    import visible_panel as panel
    descriptor=panel._read_descriptor()
    if not descriptor:raise ValueError('repair_service_unavailable')
    base=f"http://127.0.0.1:{descriptor['port']}"
    request=Request(base+'/api/repairs',data=json.dumps(payload).encode('utf-8'),method='POST',headers={
        'Authorization':'Bearer '+descriptor['token'],'X-CSRF-Token':descriptor['token'],
        'Origin':base,'Content-Type':'application/json'})
    with urlopen(request,timeout=8) as response:
        raw=response.read(262145)
        if response.status not in {200,202} or len(raw)>262144:raise ValueError('repair_service_unavailable')
    result=json.loads(raw)
    if not isinstance(result,dict):raise ValueError('repair_service_unavailable')
    return result

if __name__=='__main__':
    try:
        raw=sys.stdin.buffer.read(16385)
        if len(raw)>16384:raise ValueError('repair_input_too_large')
        print(json.dumps(dispatch(json.loads(raw.decode('utf-8'))),ensure_ascii=False))
    except Exception as exc:
        code=str(exc) if isinstance(exc,ValueError) and len(str(exc))<100 else 'repair_service_unavailable'
        print(json.dumps({'status':'unavailable','error':code}));raise SystemExit(1)
