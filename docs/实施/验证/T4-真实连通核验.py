"""少量真实模型验证。只使用系统自己的配置和预算入口，Key不进入输出。"""
import os,sys,json,sqlite3
from pathlib import Path
from datetime import datetime,timezone,date
ROOT=Path(r'D:\ai\deepseek\毕业设计');sys.path.insert(0,str(ROOT))
os.environ['DJANGO_SETTINGS_MODULE']='config.settings'
import django;django.setup()
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from planning import ai_services,services
from planning.models import Trip,AiBatch,AiCall,AiBudget,SearchRun,ConditionPatch
from aiadapter import load_config
OUT=ROOT/'docs/实施/证据/T4-真实连通.json'
NAME='T4真实连通验收（合成资料/20261026）'
KEYS={x:'codex-t4-live-20261026-'+x+'-v1' for x in ('clarify','apply','search','suggest')}

def condition(c):
 return {k:getattr(c,k) for k in ('trip_date','origin_id','depart_sod','deadline_sod','budget_cents','interest_tags','rest_intervals','candidate_codes','must_visit_codes','reservation_statements')}
def save(report):
 config=load_config();raw=json.dumps(report,ensure_ascii=False,indent=2,default=str)
 if config.api_key and config.api_key in raw:raise RuntimeError('敏感值检测失败，未输出或写入')
 OUT.write_text(raw,encoding='utf8')
def summary(batch):
 return {'id':batch.pk,'kind':batch.kind,'status':batch.status,'attempts':batch.attempts,'calculations':batch.calculations,
 'source':batch.source_label,'duration_ms':batch.duration_ms,'timing':batch.timing,'degradation_reason':batch.degradation_reason,
 'calls':list(batch.calls.values('id','source','model_id','usage','estimated_micros','settled_micros','cost_basis','finish_reason','status','error_code','duration_ms')),
 'candidates':[{'order':x.get('order'),'status':x.get('status'),'verdict':x.get('verdict')} for x in batch.candidates]}
def main():
 stage=sys.argv[1] if len(sys.argv)>1 else 'prepare'
 report=json.loads(OUT.read_text(encoding='utf8')) if OUT.exists() else {'created_utc':datetime.now(timezone.utc).isoformat(),'dataset':'SYN-DS-T0/1.0.0','stages':{},'real_call_limit':5}
 owner=get_user_model().objects.get(username='t2_admin_1025150006')
 if stage=='prepare':
  status=ai_services.ai_status();assert status['has_key'] and status['live_available'],'系统配置未就绪'
  if not report.get('trip_id'):
   stamp=datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
   with sqlite3.connect(ROOT/'db.sqlite3') as src:
    with sqlite3.connect(ROOT/'backups'/('T4-before-live-'+stamp+'-UTC.sqlite3')) as dst:src.backup(dst)
   trip=Trip.objects.create(owner=owner,name=NAME,trip_date=date(2026,10,26))
   services.confirm_conditions(user=owner,trip=trip,expected_revision=trip.revision,data={
    'origin_code':'SYN-O0','depart_sod':35100,'deadline_sod':64800,'budget_cents':5000,
    'interest_tags':['历史','自然'],'rest_intervals':[{'start_sod':43200,'end_sod':46800,'label':'固定休息'}],
    'candidate_codes':['SYN-A','SYN-B'],'must_visit_codes':['SYN-A'],'reservation_codes':[]})
   report.update(trip_id=trip.pk,budget_before=ai_services.ai_status()['budget'],live_rows_before=AiCall.objects.filter(source='live').count())
  report['prepared']=True;save(report);print(json.dumps({'prepared':True,'trip_id':report['trip_id'],'live_available':True},ensure_ascii=False));return
 trip=Trip.objects.get(pk=report['trip_id'],owner=owner)
 client=Client(raise_request_exception=False);client.force_login(owner)
 def post(action,payload):
  trip.refresh_from_db()
  existing=AiBatch.objects.filter(trip=trip,request_key=KEYS.get(action,'')).exists()
  if not existing and action in ('clarify','search','suggest'):
   assert AiCall.objects.filter(batch__trip=trip,source='live').count()<5,'真实调用上限已到'
  data={'expected_revision':trip.revision,'request_key':KEYS[action],**payload}
  if action=='apply':url=reverse('planning:ai_patch_apply',args=[trip.pk,report['patch_id']])
  else:url=reverse('planning:ai_'+action,args=[trip.pk])
  response=client.post(url,data)
  assert response.status_code==302,f'{action} HTTP={response.status_code}'
  return response
 if stage=='clarify':
  before=condition(trip.current_condition)
  post('clarify',{'text':'把单人门票预算改为60元，其他已确认条件不变。不要修改日期、候选、必去、起返时刻、休息和预约。'})
  batch=AiBatch.objects.get(trip=trip,request_key=KEYS['clarify']);report['stages']['clarify']=summary(batch)
  trip.refresh_from_db();assert condition(trip.current_condition)==before,'澄清自动改条件'
  patch=ConditionPatch.objects.get(batch=batch)
  assert patch.patch=={'budget_cents':6000},'模型拟变更字段不符合本次明确要求，停止后续调用'
  report['patch_id']=patch.pk;report['stages']['clarify']['confirmed_unchanged']=True
 elif stage=='apply':
  before=condition(trip.current_condition);post('apply',{})
  trip.refresh_from_db();after=condition(trip.current_condition)
  assert after['budget_cents']==6000
  assert all(after[k]==v for k,v in before.items() if k!='budget_cents'),'其他不变被破坏'
  report['stages']['apply']={'passed':True,'condition_id':trip.current_condition_id}
 elif stage=='search':
  post('search',{'seed':'7','source':'development','population':'80','max_generations':'60','max_submissions':'4000','wall_clock_limit_seconds':'5'})
  batch=AiBatch.objects.get(trip=trip,request_key=KEYS['search']);report['stages']['search']=summary(batch)
  assert batch.search_run_id and batch.search_run.status=='succeeded','AI+GA未产出通过方案'
  assert batch.search_run.preview_id and batch.search_run.preview.result_snapshot['formally_passed']
  assert batch.source_label=='live' and batch.attempts<=3 and batch.calculations<=3
  assert batch.search_run.input_snapshot['seed_routes'],'没有真实AI初始化种子'
  report['stages']['search'].update(run_id=batch.search_run_id,preview_id=batch.search_run.preview_id,counts=batch.search_run.counts,seed_routes=batch.search_run.input_snapshot['seed_routes'])
 elif stage=='suggest':
  runs=SearchRun.objects.filter(trip=trip).count();post('suggest',{'text':'请在当前确认条件下提供至多三条路线建议，并给出简短理由，不要放宽条件。'})
  batch=AiBatch.objects.get(trip=trip,request_key=KEYS['suggest']);report['stages']['suggest']=summary(batch)
  assert batch.status=='succeeded' and 1<=len(batch.candidates)<=3 and batch.attempts==1
  assert batch.search_run_id is None and SearchRun.objects.filter(trip=trip).count()==runs,'独立建议自动启动GA'
 elif stage=='replay':
  before=AiCall.objects.filter(batch__trip=trip).count();runs=SearchRun.objects.filter(trip=trip).count()
  post('search',{'seed':'7','source':'development','population':'80','max_generations':'60','max_submissions':'4000','wall_clock_limit_seconds':'5'})
  assert AiCall.objects.filter(batch__trip=trip).count()==before and SearchRun.objects.filter(trip=trip).count()==runs
  report['stages']['replay']={'passed':True,'model_calls_added':0,'search_runs_added':0}
 else:raise ValueError('未知核验阶段')
 trip.refresh_from_db();assert trip.adopted_plan_id is None and trip.status=='not_started','验证自动采用或开始'
 all_calls=list(AiCall.objects.filter(batch__trip=trip).values('source','usage','settled_micros','cost_basis','finish_reason','error_code'))
 assert len(all_calls)<=5 and all(x['source']=='live' for x in all_calls)
 estimate=sum(x['settled_micros'] for x in all_calls) if all(x['settled_micros'] is not None for x in all_calls) else None
 known=sum(x['settled_micros'] for x in all_calls if x['settled_micros'] is not None)
 conservative=sum(c.estimated_micros for c in AiCall.objects.filter(batch__trip=trip,cost_basis='reserved'))
 report.update(updated_utc=datetime.now(timezone.utc).isoformat(),real_calls=len(all_calls),budget_after=ai_services.ai_status()['budget'],model_usage_known=all(x['usage'].get('known') for x in all_calls),usage_estimate_micros=estimate,known_estimates_micros=known,conservative_occupied_micros=conservative,adopted=False)
 save(report);print(json.dumps({'stage':stage,'passed':True,'trip_id':trip.pk,'real_calls':report['real_calls'],'usage_estimate_micros':report['usage_estimate_micros']},ensure_ascii=False))

if __name__=='__main__':
 try:main()
 except Exception as exc:
  if OUT.exists():
   report=json.loads(OUT.read_text(encoding='utf8'))
   report['verification_failure']={'stage':sys.argv[1] if len(sys.argv)>1 else 'prepare','error_type':type(exc).__name__}
   if report.get('trip_id'):
    report['failed_stage_batches']=[summary(b) for b in AiBatch.objects.filter(trip_id=report['trip_id'])]
    report['real_calls']=AiCall.objects.filter(batch__trip_id=report['trip_id'],source='live').count()
    report['budget_after']=ai_services.ai_status()['budget']
   save(report)
  print(json.dumps({'passed':False,'error_type':type(exc).__name__,'detail':'停止后续调用；原始调用和错误请在本人验证草稿回查。'},ensure_ascii=False));sys.exit(1)
