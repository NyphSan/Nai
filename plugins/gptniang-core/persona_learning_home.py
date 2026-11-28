"""Read the original scoped learning catalog; corrections use its existing CAS API."""
from contextlib import closing
from datetime import datetime,timedelta,timezone,date
import json
import hashlib
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import urlsplit
import uuid

SHANGHAI=timezone(timedelta(hours=8))
LIMIT=200
AGENDA_LIMIT=100

def _canonical_hash(value):
    encoded=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()

def _safe_attempt_history(raw_history,item,safe_failure_categories,safe_failure_phases,raw_last_result=None):
    if not isinstance(raw_history,list):
        return [],'unverified'
    if len(raw_history)>3:
        return [],'unverified'
    required={'attempt_no','started_at','completed_at','trigger_id','status','action_kind',
              'source','source_sha256','question_id','question_revision','result_hash','summary_hash'}
    attempts=[]
    seen=set()
    for entry in raw_history:
        if not isinstance(entry,dict) or set(entry)- (required|{'model_failure','reason'}) or not required.issubset(entry):
            return [],'unverified'
        if entry.get('summary_hash') != _canonical_hash({key:value for key,value in entry.items() if key!='summary_hash'}):
            return [],'unverified'
        attempt_no=entry.get('attempt_no')
        trigger_id=entry.get('trigger_id')
        status=entry.get('status')
        reason=entry.get('reason')
        source=entry.get('source')
        source_sha256=entry.get('source_sha256')
        question_id=entry.get('question_id')
        question_revision=entry.get('question_revision')
        result_hash=entry.get('result_hash')
        started_at=entry.get('started_at')
        completed_at=entry.get('completed_at')
        if (type(attempt_no) is not int or not 1<=attempt_no<=3
                or (trigger_id is not None and (not isinstance(trigger_id,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}',trigger_id)))
                or not isinstance(status,str) or status not in {'learned','no_learning','failed','source_unreadable','updated','no_work','stale'}
                or ('reason' in entry and reason is not None and (not isinstance(reason,str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}',reason)))
                or entry.get('action_kind')!='public_read'
                or _safe_https_url(source) is None or source!=item.get('url')
                or (source_sha256 is not None and (not isinstance(source_sha256,str) or not re.fullmatch(r'[a-f0-9]{64}',source_sha256)))
                or (started_at is not None and not _valid_instant(started_at)) or not _valid_instant(completed_at)
                or (started_at is not None and datetime.fromisoformat(started_at.replace('Z','+00:00')) > datetime.fromisoformat(completed_at.replace('Z','+00:00')))
                or not isinstance(result_hash,str) or not re.fullmatch(r'[a-f0-9]{64}',result_hash)
                or (question_id is None) != (question_revision is None)
                or (question_id is not None and (not isinstance(question_id,str)
                    or not re.fullmatch(r'[a-f0-9]{32}',question_id) or type(question_revision) is not int or question_revision<1))
                or question_id!=item.get('question_id') or question_revision!=item.get('question_revision')):
            return [],'unverified'
        model_failure=entry.get('model_failure')
        if model_failure is not None:
            if (status!='failed' or reason!='model_execution_failed' or not isinstance(model_failure,dict)
                    or not set(model_failure).issubset({'category','phase','agent_run_id'})
                    or not isinstance(model_failure.get('category'),str)
                    or model_failure['category'] not in safe_failure_categories
                    or ('phase' in model_failure and (not isinstance(model_failure['phase'],str)
                        or model_failure['phase'] not in safe_failure_phases))
                    or ('agent_run_id' in model_failure and (not isinstance(model_failure['agent_run_id'],str)
                        or not re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}',model_failure['agent_run_id'])))):
                return [],'unverified'
        identity=(attempt_no,trigger_id,result_hash)
        if identity in seen:
            return [],'unverified'
        seen.add(identity)
        projected={key:entry[key] for key in required if key!='summary_hash'}
        projected['summary_hash']=entry['summary_hash']
        if 'reason' in entry:
            projected['reason']=entry['reason']
        if model_failure is not None:
            projected['model_failure']={key:model_failure[key] for key in ('category','phase','agent_run_id') if key in model_failure}
        attempts.append(projected)
    incomplete_claim=(item.get('status') in {'claimed','running'}
                      or item.get('status')=='retryable' and item.get('lifecycle')=='lease_expired')
    if raw_history and not incomplete_claim and item.get('status') in {'retryable','learned','no_learning','failed','source_unreadable','updated','no_work'}:
        current=(item.get('attempt_count'),item.get('last_trigger_id'),item.get('result_hash'))
        if (type(current[0]) is not int or not isinstance(current[2],str)
                or not re.fullmatch(r'[a-f0-9]{64}',current[2])
                or (current[1] is not None and not isinstance(current[1],str))
                or not any((entry['attempt_no'],entry['trigger_id'],entry['result_hash'])==current for entry in attempts)):
            return [],'unverified'
        if isinstance(raw_last_result,dict) and _canonical_hash(raw_last_result)!=item.get('result_hash'):
            return [],'unverified'
    elif raw_history and incomplete_claim:
        # A fresh claim advances attempt_count/trigger_id before the next result
        # exists. Keep verified older attempts; the previous result hash can
        # still bind last_result, but the history tail need not match this claim.
        if isinstance(raw_last_result,dict) and item.get('result_hash') and _canonical_hash(raw_last_result)!=item.get('result_hash'):
            return [],'unverified'
    attempts.sort(key=lambda entry:(entry['attempt_no'],entry['started_at']))
    return attempts,'ok' if attempts else 'empty'

def _valid_instant(value):
    if not isinstance(value,str) or not value:
        return False
    try:
        return datetime.fromisoformat(value.replace('Z','+00:00')).tzinfo is not None
    except (ValueError,OverflowError):
        return False

def _agenda_projection(root,scope):
    """Read the same-scope wake agenda without creating or advancing it."""
    try:
        from companion_learning_agenda import read_agenda
    except ImportError:
        return {'status':'unavailable','items':[],'error':'agenda_module_missing'}
    try:
        value=read_agenda(root,scope,limit=AGENDA_LIMIT)
    except Exception as exc:
        # Keep the home page usable, while making an adapter failure visible.
        return {'status':'unavailable','items':[],'error':'agenda_read_failed','error_type':type(exc).__name__}
    if not isinstance(value,dict) or value.get('status') not in {'ok','empty','unavailable'} or not isinstance(value.get('items',[]),list):
        return {'status':'unavailable','items':[],'error':'agenda_response_invalid'}
    if value.get('status')=='unavailable':
        return {'status':'unavailable','items':[],'error':str(value.get('error') or 'agenda_unavailable')[:80]}
    fields=('agenda_id','item_id','source_kind','source_id','source_hash','source_revision','candidate_id','revision','question','url','action_kind','status','attempt_count','lease_until','updated_at','started_at','lifecycle','resumable','question_id','question_revision','last_trigger_id','result_hash')
    try:
        from companion_errors import SAFE_FAILURE_CATEGORIES,SAFE_FAILURE_PHASES
    except ImportError:
        SAFE_FAILURE_CATEGORIES,SAFE_FAILURE_PHASES=set(),set()
    items=[]
    for raw in value.get('items',[])[:AGENDA_LIMIT]:
        if not isinstance(raw,dict):
            continue
        item={key:raw.get(key) for key in fields if key in raw}
        question_id=item.get('question_id')
        if not isinstance(question_id,str) or not re.fullmatch(r'[a-f0-9]{32}',question_id):item.pop('question_id',None)
        question_revision=item.get('question_revision')
        if type(question_revision) is not int or question_revision<1:item.pop('question_revision',None)
        # Source questions and result notes are display text for the bound owner scope;
        # never copy the original chat body or internal model/token material.
        if isinstance(item.get('question'),str):item['question']=item['question'][:240]
        url=item.get('url')
        safe_url=_safe_https_url(url)
        if safe_url is None:
            item.pop('url',None)
        else:item['url']=safe_url
        last=raw.get('last_result')
        if isinstance(last,dict):
            safe={key:last[key] for key in ('status','reason','source_sha256','event_id','event_hash','candidate_id','revision','candidate_state','next_source_error') if key in last and isinstance(last[key],(str,int,float,bool,type(None)))}
            for key,val in list(safe.items()):
                if isinstance(val,str):safe[key]=val[:240]
            result_source=last.get('source')
            verified_result_source=_safe_https_url(result_source)
            if verified_result_source is not None:safe['source']=verified_result_source
            result_question_id=last.get('question_id')
            if isinstance(result_question_id,str) and re.fullmatch(r'[a-f0-9]{32}',result_question_id):
                safe['question_id']=result_question_id
            result_question_revision=last.get('question_revision')
            if type(result_question_revision) is int and result_question_revision>0:
                safe['question_revision']=result_question_revision
            next_source=last.get('next_source')
            if isinstance(next_source,dict):
                projected={key:next_source[key][:240] for key in ('question','source','url') if isinstance(next_source.get(key),str)}
                if projected:
                    if 'url' in projected:
                        safe_url=_safe_https_url(projected['url'])
                        if safe_url is None:projected.pop('url')
                        else:projected['url']=safe_url
                    safe['next_source']=projected
            local=last.get('local_result')
            if isinstance(local,dict):
                local_safe={key:local[key] for key in ('action','reason','changed') if key in local and isinstance(local[key],(str,int,float,bool,type(None)))}
                for side in ('before','after'):
                    state=local.get(side)
                    if isinstance(state,dict):
                        local_safe[side]={key:state[key] for key in ('candidate_id','revision','state','review_required','use_count','trial_started_at','trial_deadline','applicability_sha256') if key in state and isinstance(state[key],(str,int,float,bool,type(None)))}
                if local_safe:safe['local_result']=local_safe
            item['last_result']=safe
        else:item['last_result']=None
        if not isinstance(item.get('last_trigger_id'),str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}',item['last_trigger_id']):item.pop('last_trigger_id',None)
        if not isinstance(item.get('result_hash'),str) or not re.fullmatch(r'[a-f0-9]{64}',item['result_hash']):item.pop('result_hash',None)
        history_source_kinds={'own_question_lead','own_question_material','agenda_follow_up','agenda_entity_review'}
        eligible_history=(item.get('source_kind') in history_source_kinds and item.get('action_kind')=='public_read'
                          and isinstance(item.get('question_id'),str) and type(item.get('question_revision')) is int)
        raw_history=raw.get('attempt_history',[])
        if eligible_history:
            history,history_status=_safe_attempt_history(raw_history,item,SAFE_FAILURE_CATEGORIES,SAFE_FAILURE_PHASES,raw.get('last_result'))
        else:
            history,history_status=[], 'empty' if not raw_history else 'unverified'
        item['attempt_history']=history
        item['attempt_history_status']=history_status
        items.append(item)
    return {'status':value.get('status'),'items':items}

def _safe_https_url(value):
    if not isinstance(value,str) or any(ch in value for ch in '\r\n\t'):
        return None
    try:
        parsed=urlsplit(value)
        if parsed.scheme=='https' and parsed.hostname and not parsed.username and not parsed.password:return value
    except ValueError:pass
    return None

def _verified_wake_learning(conn,key,scope,candidate,agenda):
    """Return source provenance only when the agenda, event, hashes and candidate agree."""
    meta=candidate.get('metadata') if isinstance(candidate,dict) else None
    if not isinstance(meta,dict) or meta.get('source_plugin')!='companion-wake-agenda@1.0.0':return None
    event_id,source_hash=meta.get('source_event_id'),meta.get('source_hash')
    if not isinstance(event_id,str) or not isinstance(source_hash,str) or not re.fullmatch(r'[0-9a-f]{64}',source_hash):return None
    if agenda.get('status') not in {'ok','empty'}:return None
    matched=None
    for row in agenda.get('items',[]):
        result=row.get('last_result')
        if not isinstance(result,dict) or result.get('status')!='learned' or result.get('candidate_id')!=candidate.get('candidate_id'):continue
        expected=f"agenda-learning:{key[:16]}:{hashlib.sha256(str(row.get('agenda_id','')).encode('utf-8')).hexdigest()[:32]}"
        if (event_id==expected and result.get('event_id')==event_id and result.get('event_hash')==source_hash
                and row.get('status') in {'learned','retired'}):
            matched=row;break
    if matched is None:return None
    stored=conn.execute('SELECT event_json,state,candidate_id FROM experience_events WHERE scope_key=? AND event_id=? AND source_hash=?',(key,event_id,source_hash)).fetchone()
    if not stored or stored[1]!='settled':return None
    try:
        event=json.loads(stored[0])
        if (not isinstance(event,dict) or event.get('event_id')!=event_id or event.get('source_hash')!=source_hash
                or event.get('event_kind')!='exploration' or event.get('actor_id')!='nai' or event.get('outcome')!='learned'):
            return None
        facts=event.get('facts')
        if not isinstance(facts,str) or hashlib.sha256(facts.encode('utf-8')).hexdigest()!=source_hash:return None
        import companion_growth_store as growth
        growth._validate_source(conn,key,event_id,source_hash)
        legacy_candidate=stored[2]
        if not isinstance(legacy_candidate,str) or not conn.execute(
            'SELECT 1 FROM experience_candidates WHERE scope_key=? AND candidate_id=? AND event_id=? AND source_hash=?',
            (key,legacy_candidate,event_id,source_hash)).fetchone():return None
        from companion_daily_learning import _parse_agenda_learning_facts
        parsed=_parse_agenda_learning_facts(facts)
        if not parsed:return None
        url=_safe_https_url(parsed.get('source'))
        if not url or matched.get('url')!=url:return None
        if result.get('source_sha256') not in (None,parsed.get('source_sha256')):return None
        if (not isinstance(parsed.get('source_sha256'),str)
                or not re.fullmatch(r'[0-9a-f]{64}',parsed['source_sha256'])):return None
        revision=candidate.get('revision')
        meta_hash=meta.get('source_hash')
        if meta_hash!=source_hash or meta.get('source_event_id')!=event_id:return None
        candidate_created=candidate.get('created_at')
        return {'event_id':event_id,'event_hash':source_hash,'occurred_at':event.get('occurred_at'),
                'question':parsed['question'],'url':url,'source_sha256':parsed['source_sha256'],
                'summary':candidate.get('summary'),'revision':revision,'created_at':candidate_created}
    except Exception:
        return None

def _agenda_candidates(root,scope,database,agenda):
    if agenda.get('status') not in {'ok','empty'}:return
    if not database.is_file():
        for item in agenda.get('items',[]):
            if item.get('candidate_id'):item['source_candidate']={'candidate_id':item['candidate_id'],'status':'unavailable_in_scope'}
            if isinstance(item.get('last_result'),dict) and item['last_result'].get('candidate_id'):
                item['result_candidate']={'candidate_id':item['last_result']['candidate_id'],'status':'unavailable_in_scope','later_use':[]}
        return
    try:
        from companion_memory_catalog import _connect_readonly
        import companion_growth_store as growth
        from companion_learning_usage import list_usage
        with closing(_connect_readonly(database)) as conn:
            tables={r[0]for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'growth_candidates' not in tables:
                for item in agenda.get('items',[]):
                    if item.get('candidate_id'):item['source_candidate']={'candidate_id':item['candidate_id'],'status':'unavailable_in_scope'}
                    if isinstance(item.get('last_result'),dict) and item['last_result'].get('candidate_id'):
                        item['result_candidate']={'candidate_id':item['last_result']['candidate_id'],'status':'unavailable_in_scope','later_use':[]}
                return
            for item in agenda.get('items',[]):
                source_id=item.get('candidate_id')
                if isinstance(source_id,str) and source_id:
                    candidate=growth.get_candidate(conn,scope,source_id,read_only=True)
                    item['source_candidate']={'candidate_id':source_id,'status':'available' if candidate else 'unavailable_in_scope'}
                    if candidate:
                        item['source_candidate'].update(state=candidate.get('state'),current_revision=candidate.get('revision'),
                            revision_changed=item.get('revision') is not None and item.get('revision')!=candidate.get('revision'))
                last=item.get('last_result')
                result_id=last.get('candidate_id') if isinstance(last,dict) else None
                if isinstance(result_id,str) and result_id:
                    candidate=growth.get_candidate(conn,scope,result_id,read_only=True)
                    result={'candidate_id':result_id,'status':'available' if candidate else 'unavailable_in_scope','later_use':[]}
                    if candidate:
                        result.update(state=candidate.get('state'),current_revision=candidate.get('revision'),
                            revision=last.get('revision'),revision_changed=last.get('revision') is not None and last.get('revision')!=candidate.get('revision'))
                        uses=list_usage(conn,scope,candidate_id=result_id,limit=50)
                        result['later_use']=[{key:use.get(key) for key in ('candidate_id','revision','stage','outcome','run_id','turn_id','receipt_id') if use.get(key) is not None} for use in uses]
                    item['result_candidate']=result
    except Exception as exc:
        agenda['status']='unavailable';agenda['error']='agenda_candidate_read_failed';agenda['error_type']=type(exc).__name__;agenda['items']=[]

def _runtime(project):
    path=str(Path(project)/'tools/companion-runtime')
    if path not in sys.path:sys.path.insert(0,path)

def _dates(day,now=None):
    now=now or datetime.now(timezone.utc)
    if now.tzinfo is None:raise ValueError('clock_invalid')
    today=now.astimezone(SHANGHAI).date()
    days=[(today-timedelta(days=i)).isoformat() for i in range(7)]
    day=day or days[0]
    if not isinstance(day,str) or day not in days:raise ValueError('day_outside_recent_week')
    start=datetime.combine(date.fromisoformat(day),datetime.min.time(),tzinfo=SHANGHAI).astimezone(timezone.utc)
    return day,days,start.isoformat(),(start+timedelta(days=1)).isoformat()

def _tool_projection(root,scope,key,rows,catalog_conn):
    from companion_learning_merge import project_learning_experiences
    from persona_task_files import _open,_row,TaskFileError
    if scope['kind']=='private':database=Path(root)/'qq-worker-state/deferred-tasks.sqlite'
    else:
        identity=hashlib.sha256(json.dumps(dict(sessionId=scope['sessionId'],groupId=scope['conversationId'],botId=scope['botId'],accountId=scope['botId']),separators=(',',':')).encode()).hexdigest()
        database=Path(root)/'qq-group-worker-state'/f'deferred-{identity}.sqlite'
    task_db=None
    try:task_db,_=_open(database)
    except (TaskFileError,OSError,sqlite3.Error):pass
    records=[]
    for item in rows:
        meta=item['metadata'];eid=meta.get('source_event_id','');source_hash=meta.get('source_hash','')
        record=dict(record_id=item['candidate_id'],source_event_id=eid,source_hash=source_hash,scope_key=key,activity_category='tool',source_refs=item['sources'])
        event_row=catalog_conn.execute('SELECT event_json FROM experience_events WHERE scope_key=? AND event_id=? AND source_hash=?',(key,eid,source_hash)).fetchone()
        try:
            event=json.loads(event_row[0]) if event_row else {}
            match=re.fullmatch(r'task:([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?::([0-9a-f]{64}))?',eid)
            task=_row(task_db,match[1],scope) if task_db is not None and match else None
            if task:
                capability=json.loads(task['input_json']).get('capability','tool')
                record['activity_category']=capability
                outcome=event.get('outcome');mode=(event.get('tool_method')or{}).get('mode')
                action='preview:'+mode if mode in {'native_attachment','recovered_original'} else 'result_observation'
                identity=[task['task_id'],task['result_hash'],action,outcome] if match[2] else [task['task_id'],task['result_hash'],outcome]
                digest=hashlib.sha256(json.dumps(identity,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
                if digest==source_hash and (not match[2] or match[2]==digest):
                    record.update(task_id=task['task_id'],result_sha256=task['result_hash'],action=action,outcome=outcome)
        except (ValueError,TypeError,KeyError,TaskFileError,sqlite3.Error):pass
        records.append(record)
    if task_db:task_db.close()
    projection=project_learning_experiences(records)
    labels={'drawing':'绘画与成图复验','engineering_repair':'功能修复','tool':'关联不足的工具记录'}
    groups=[]
    for group in projection['activity_groups']:
        ids=set(group['record_ids'])
        groups.append({**group,'title':labels.get(group['category'],group['category']),'items':[item for item in rows if item['candidate_id'] in ids],
                       'duplicate_groups':[g for g in projection['duplicate_groups'] if set(g['record_ids'])<=ids]})
    return groups,projection

def learning_home(project,root,scope,payload=None,*,day=None,now=None):
    _runtime(project)
    import companion_memory_catalog as catalog
    import companion_growth_store as growth
    from persona_growth import grow,_basis
    try:
        selected,days,start,end=_dates(day,now)
        if payload is not None:
            if not isinstance(payload,dict) or payload.get('action')!='modify':return 400,{'error':'invalid_learning_correction'}
            return grow(project,root,scope,payload)
        key,_=growth.normalize_scope(scope)
        database=catalog._database_path(Path(root),create=False)
        result=dict(status='empty',day=selected,days=days,items=[],tool_groups=[],daily={'status':'not_observed'},agenda=_agenda_projection(root,scope),truncated=False)
        from companion_daily_learning import get_day
        result['daily']=get_day(root,scope,selected)
        if result['daily'].get('status')=='not_scheduled':result['daily']['status']='not_scheduled_for_scope'
        reason_labels={'learning_paused':'当前自主学习已暂停','allowlist_not_trusted':'资料不在当前可信读取范围','reader_failed':'公开资料读取失败','reader_invalid':'读取结果无法核验','reflection_not_supported':'这次材料没有形成有据的新理解','reflection_keywords_invalid':'理解与检索线索未通过核验','daily_event_too_large':'本次来源记录超过保存范围','experience_enqueue_failed':'学习结果尚未保存到原经历库','daily_attempt_limit':'今日已达到有界尝试次数，保留原结果','daily_learning_runner_failed':'本次学习执行未完成'}
        reason_labels['already_learned_review']='复习了已有收获，没有重复新增学习记录'
        if result['daily'].get('reason'):result['daily']['reason']=reason_labels.get(result['daily']['reason'],'本次学习尚未完成，原执行记录保留具体原因')
        if not database.is_file():return 200,result
        with closing(catalog._connect_readonly(database)) as conn:
            tables={r[0]for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'growth_candidates' not in tables:return 200,result
            ids=conn.execute("SELECT candidate_id FROM growth_candidates WHERE scope_key=? AND julianday(created_at)>=julianday(?) AND julianday(created_at)<julianday(?) ORDER BY created_at DESC,candidate_id LIMIT ?",(key,start,end,LIMIT+1)).fetchall()
            result['truncated']=len(ids)>LIMIT
            for (cid,) in ids[:LIMIT]:
                item=growth.get_candidate(conn,scope,cid,read_only=True)
                if not item:continue
                basis=_basis(conn,key,item);meta=item.get('metadata')or{}
                kind=meta.get('source_event_kind');eid=meta.get('source_event_id')or''
                source_type='daily' if eid.startswith('daily-learning:') else 'tool' if kind=='tool_result' else 'chat' if kind in {'chat','conversation','explicit_correction','commitment'} else 'other'
                wake_origin=_verified_wake_learning(conn,key,scope,item,result['agenda']) if source_type=='other' else None
                if wake_origin:
                    source_type='wake_learning'
                    sources=[]
                    for source in basis['sources']:
                        if source.get('id')==wake_origin['event_id']:
                            sources.append({'id':wake_origin['event_id'],'status':'available','title':'已核验的唤醒学习事件','at':wake_origin['occurred_at']})
                        else:sources.append(source)
                    sources.append({'id':'agenda-learning-public-source','status':'available','url':wake_origin['url'],'title':'本次实际读取的公开材料','at':wake_origin['occurred_at']})
                else:sources=basis['sources']
                reason='主动唤醒后实际阅读公开材料并形成的理解，已核对同范围事件与候选来源' if wake_origin else '来自原交流中的有据理解' if source_type=='chat' else '来自主动读到的材料' if source_type=='daily' else '来自原工具任务的结果复验' if source_type=='tool' else '来源类型尚待核实'
                display_kind='唤醒学习' if wake_origin else item['kind']
                result['items'].append(dict(candidate_id=cid,revision=item['revision'],summary=item['summary'],state=item['state'],kind=display_kind,source_type=source_type,created_at=item['created_at'],reason=reason,sources=sources,history=basis['history'],applicability=item['applicability'],later_use=[],metadata=meta))
        from companion_learning_usage import list_usage
        with closing(catalog._connect_readonly(database)) as conn:
            for item in result['items']:
                usages=list_usage(conn,scope,candidate_id=item['candidate_id'],limit=50)
                item['later_use']=[{**row,'status':row['outcome'] if row['stage']=='accepted_reply' else row['stage'],'excerpt':row.get('evidence_excerpt',''),'source_task_ref':row['turn_id']} for row in usages]
                if not usages:item['later_use']=[{'status':'opportunity_not_seen','basis':'尚未有可核的后续使用记录，不据此判断已经采用。'}]
            tools=[row for row in result['items'] if row['source_type']=='tool']
            if tools:
                result['tool_groups'],result['tool_projection']=_tool_projection(root,scope,key,tools,conn)
                result['items']=[row for row in result['items'] if row['source_type']!='tool']
        # Shared helpers are read-only adapters. They never initialize a catalog on GET.
        for item in result['items']:
            if item['source_type']=='daily' and result['daily'].get('candidate_id')==item['candidate_id']:
                item['reason']='从问题“'+str(result['daily'].get('question',''))+'”出发；'+str(result['daily'].get('source_title') or '原公开材料')
                material_url=result['daily'].get('source')
                if isinstance(material_url,str) and material_url.startswith('https://'):
                    item['sources'].append({'id':'public-material','status':'available','url':material_url,'title':result['daily'].get('source_title') or '本次实际读取的公开材料','excerpt':str(result['daily'].get('quote')or'')[:240],'at':result['daily'].get('updated_at')})
                result['daily']['recorded_candidate_revision']=result['daily'].get('revision')
                result['daily']['current_candidate_revision']=item['revision']
        _agenda_candidates(root,scope,database,result['agenda'])
        result['status']='ok' if result['items'] else 'empty'
        return 200,result
    except (growth.GrowthStoreError,ValueError) as exc:return 400,{'error':str(exc)}
    except (OSError,sqlite3.Error):return 503,{'error':'learning_home_unavailable'}
