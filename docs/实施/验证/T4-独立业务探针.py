"""Codex独立业务边界。单独SQLite、人工HTTP响应，绝不访问真实服务。"""
import sys,os,json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
ROOT=Path(r'D:\ai\deepseek\毕业设计')
sys.path.insert(0,str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')
os.environ['DEEPSEEK_API_KEY']=''
os.environ['DEEPSEEK_CONFIG_PATH']=str(ROOT/'review-NO-REAL-KEY.json')
os.environ.pop('DEEPSEEK_PRICE_JSON',None)
import django
django.setup()
from django.conf import settings
settings.DATABASES['default']['TEST']['NAME']=ROOT/'review_t4_business.sqlite3'
from django.test.runner import DiscoverRunner
from django.db.models import F
from django.urls import reverse
from planning.testutils import T2TestCase
from planning import ai_services as ai
from planning.models import AiBatch,AiCall,ConditionPatch,Trip,AiBudget,AiLedger
from planning.errors import DomainError
from aiadapter import DeepSeekClient,AiConfig,PriceTable,MockTransport,MockResponse

PRICE=PriceTable(version='review20261026-peak',source_date='2026-10-26',input_micros_per_million=2_000_000,
 cached_input_micros_per_million=40_000,output_micros_per_million=8_000_000)
CFG=AiConfig(api_key='test-only-review-key',price_table=PRICE)
def response(data):
 return MockResponse(body={'model':'deepseek-flash','choices':[{'finish_reason':'stop','message':{'content':json.dumps(data,ensure_ascii=False)}}],
 'usage':{'prompt_tokens':100,'prompt_cache_hit_tokens':0,'prompt_cache_miss_tokens':100,'completion_tokens':50,'total_tokens':150}})

class AiBusinessTests(T2TestCase):
 def client_for(self,items):return DeepSeekClient(CFG,MockTransport(items))
 def clarify(self,trip,client,text='预算改成60元，其他不变',key='review-patch'):
  trip.refresh_from_db()
  with patch.object(ai,'build_client',return_value=client):
   return ai.propose_condition_patch(user=self.alice,trip=trip,expected_revision=trip.revision,user_text=text,request_key=key)[0]
 def search(self,trip,client,key='review-search'):
  trip.refresh_from_db();params,seed=ai.search_services.parse_params({'seed':'7','population':'20','max_generations':'2','max_submissions':'60','wall_clock_limit_seconds':'20'})
  with patch.object(ai,'build_client',return_value=client):
   return ai.run_ai_assisted_search(user=self.alice,trip=trip,expected_revision=trip.revision,params=params,seed=seed,request_key=key)[0]
 def apply(self,trip,pid,key='review-apply'):
  trip.refresh_from_db()
  return ai.apply_condition_patch(user=self.alice,trip=trip,patch_id=pid,expected_revision=trip.revision,request_key=key)[0]

 def test_budget_patch_requires_confirmation_and_preserves_other_fields(self):
  trip=self.ready_trip(rests=());old=trip.current_condition
  result=self.clarify(trip,self.client_for([response({'patch':{'budget_cents':6000}})]))
  self.assertTrue(result['ok']);trip.refresh_from_db();self.assertEqual(trip.current_condition_id,old.pk)
  self.apply(trip,result['patch_id']);trip.refresh_from_db();new=trip.current_condition
  self.assertEqual(new.budget_cents,6000)
  for name in ['candidate_codes','must_visit_codes','depart_sod','deadline_sod','interest_tags']:
   self.assertEqual(getattr(new,name),getattr(old,name),name+'未表达变更却被修改')

 def test_date_patch_changes_trip_and_condition_date(self):
  trip=self.ready_trip(rests=())
  result=self.clarify(trip,self.client_for([response({'patch':{'date':'2026-10-27'}})]),text='日期改为2026年10月27日，其他不变')
  self.assertTrue(result['ok']);self.apply(trip,result['patch_id']);trip.refresh_from_db()
  self.assertEqual(str(trip.trip_date),'2026-10-27','界面显示已应用日期但实际未变')
  self.assertEqual(str(trip.current_condition.trip_date),'2026-10-27')
  active=self.adopted_started_trip(rests=())
  self.assertEqual(self.report(active,'date-active-facts',current='12:00',current_location_code='SYN-A',place_code='SYN-A',arrive='10:00',visit_start='10:00',leave='12:00',result='completed',payment_yuan='30').status_code,302)
  active.refresh_from_db();old_date=active.trip_date;old_condition=active.current_condition_id
  old_visits=list(active.visits.order_by('pk').values())
  try:
   proposal=self.clarify(active,self.client_for([response({'patch':{'date':'2026-10-28'}})]),text='把日期改为2026年10月28日',key='active-date-change')
   if proposal.get('ok'):self.apply(active,proposal['patch_id'],key='apply-active-date')
  except DomainError:pass
  active.refresh_from_db()
  self.assertEqual(active.trip_date,old_date,'AI确认改写了已开始行程的历史日期，绕过既有表单限制')
  self.assertEqual(active.current_condition_id,old_condition)
  self.assertEqual(list(active.visits.order_by('pk').values()),old_visits)

 def test_rest_interval_patch_can_be_reviewed_and_confirmed(self):
  trip=self.ready_trip(rests=())
  result=self.clarify(trip,self.client_for([response({'patch':{'rest_intervals':[[43200,46800]]}})]),text='休息改为12点到13点')
  self.assertTrue(result['ok']);self.apply(trip,result['patch_id']);trip.refresh_from_db()
  self.assertEqual([list(x[:2]) for x in trip.current_condition.rest_intervals],[[43200,46800]])

 def test_chat_can_collect_initial_conditions_before_form_confirmation(self):
  trip=self.create_trip()
  c=self.client_for([response({'patch':{},'questions':['请确认起点、出发时间和预算。']})])
  result=self.clarify(trip,c,text='我想安排一天旅游，请帮我整理条件')
  self.assertTrue(result.get('questions') or result.get('patch_id'),'首次澄清无入口')
  trip.refresh_from_db();self.assertIsNone(trip.current_condition_id)

 def test_first_pass_stops_model_and_does_not_adopt(self):
  trip=self.ready_trip(rests=());packet=replace(response({'order':['SYN-A','SYN-B'],'reason':'人工测试候选'}),delay_seconds=.05)
  c=self.client_for([packet])
  result=self.search(trip,c)
  self.assertEqual(len(c.transport.calls),1)
  batch=AiBatch.objects.get(pk=result['batch_id'])
  self.assertEqual(batch.attempts,1);self.assertEqual(batch.calculations,1)
  self.assertGreaterEqual(batch.duration_ms,40,'人工模型实际等待50ms却未计入批次耗时')
  self.assertGreaterEqual(batch.duration_ms,batch.search_run.duration_ms,'端到端耗时小于其中GA耗时')
  self.assertTrue(batch.search_run_id);trip.refresh_from_db();self.assertIsNone(trip.adopted_plan_id)

 def test_three_timeouts_do_not_calculate_fake_candidates(self):
  trip=self.ready_trip(rests=());c=self.client_for([MockResponse(raise_timeout=True) for _ in range(3)])
  result=self.search(trip,c);b=AiBatch.objects.get(pk=result['batch_id'])
  self.assertEqual(len(c.transport.calls),3);self.assertEqual(b.attempts,3);self.assertEqual(b.calculations,0)
  self.assertTrue(b.degradation_reason);self.assertEqual(b.calls.count(),3)

 def test_missing_must_visit_retains_failure_and_derived_seed(self):
  trip=self.ready_trip(rests=());c=self.client_for([response({'order':['SYN-B']}) for _ in range(3)])
  result=self.search(trip,c);b=AiBatch.objects.get(pk=result['batch_id'])
  self.assertTrue(b.derived_seeds,'合法但缺必去的原候选未形成可追溯派生种子')
  self.assertFalse(b.first_pass_stage,'原始失败被改写为原始通过')
  self.assertTrue(all('SYN-A' in x['order'] for x in b.derived_seeds))
  self.assertTrue(all(x.get('status')!='passed' for x in b.candidates))

 def test_ai_search_idempotency_survives_initial_to_running(self):
  trip=self.ready_trip(rests=());c=self.client_for([response({'order':['SYN-A','SYN-B']})])
  r=self.search(trip,c,key='cross-state');b=AiBatch.objects.get(pk=r['batch_id'])
  self.assertEqual(self.adopt(trip,b.search_run.preview_id,'adopt-cross').status_code,302)
  self.assertEqual(self.start(trip,'start-cross').status_code,302)
  second=self.search(trip,c,key='cross-state')
  self.assertEqual(second['batch_id'],r['batch_id']);self.assertEqual(len(c.transport.calls),1)

 def test_same_key_different_long_text_is_rejected(self):
  trip=self.ready_trip(rests=());prefix='其他不变，'+('请保留原条件。'*40)
  self.clarify(trip,self.client_for([response({'patch':{'budget_cents':6000}})]),text=prefix+'预算60元',key='long-text')
  with self.assertRaises(Exception):
   self.clarify(trip,self.client_for([response({'patch':{'budget_cents':7000}})]),text=prefix+'预算70元',key='long-text')

 def test_unstarted_trip_with_ai_records_can_be_deleted(self):
  trip=self.ready_trip(rests=());self.clarify(trip,self.client_for([response({'patch':{'budget_cents':6000}})]))
  trip.refresh_from_db();self.client.raise_request_exception=False
  res=self.client.post(reverse('planning:delete',args=[trip.pk]),{'expected_revision':trip.revision})
  self.assertEqual(res.status_code,302,'AI记录外键保护破坏未开始草稿删除')
  self.assertFalse(Trip.objects.filter(pk=trip.pk).exists())

 def test_no_key_clarification_does_not_fabricate_model_calls(self):
  trip=self.ready_trip(rests=())
  c=DeepSeekClient(AiConfig(api_key='',price_table=PRICE))
  result=self.clarify(trip,c)
  b=AiBatch.objects.get(pk=result['batch_id'])
  self.assertFalse(result['ok']);self.assertEqual(b.attempts,0,'无网络调用却记为一次模型尝试')
  self.assertEqual(b.calls.count(),0,'无Key产生虚构mock调用')

 def test_raw_failed_response_is_preserved(self):
  trip=self.ready_trip(rests=());token='REVIEW-RAW-INVALID-JSON'
  c=self.client_for([MockResponse(raw_text=token) for _ in range(3)])
  result=self.search(trip,c);b=AiBatch.objects.get(pk=result['batch_id'])
  text=' '.join(b.calls.values_list('response_excerpt',flat=True))
  self.assertIn(token,text,'HTTP响应解析失败后原响应被丢弃')

 def test_suggestion_does_not_start_ga_and_rejects_changed_basis(self):
  trip=self.ready_trip(rests=())
  class Changing(MockTransport):
   def post_json(self,*a,**kw):
    Trip.objects.filter(pk=trip.pk).update(revision=F('revision')+1)
    return super().post_json(*a,**kw)
  c=DeepSeekClient(CFG,Changing([response({'items':[{'order':['SYN-A','SYN-B']} ]})]))
  with patch.object(ai,'build_client',return_value=c),patch.object(ai.search_services,'run_measured_search',side_effect=AssertionError('建议自动启动GA')):
   result=ai.run_standalone_suggestion(user=self.alice,trip=trip,expected_revision=trip.revision,user_text='调整建议',request_key='changed-suggest')[0]
  b=AiBatch.objects.get(pk=result['batch_id'])
  self.assertIn(b.status,{'rejected','failed'},'状态改变后旧建议仍标可用')
  self.assertIsNone(b.search_run_id)

 def test_inflight_same_key_never_starts_second_model_call(self):
  trip=self.ready_trip(rests=());network=[];outer=self
  normal=self.client_for([response({'order':['SYN-A','SYN-B']})])
  original_post=normal.transport.post_json
  def count_second(*args,**kw):network.append('second-request');return original_post(*args,**kw)
  normal.transport.post_json=count_second
  class Reenter(MockTransport):
   def post_json(self,*args,**kw):
    network.append('first-request')
    try:outer.search(trip,normal,key='inflight-same')
    except Exception:pass  # 正确实现应以“正在处理”拒绝第二次请求。
    return super().post_json(*args,**kw)
  c=DeepSeekClient(CFG,Reenter([response({'order':['SYN-A','SYN-B']})]))
  self.search(trip,c,key='inflight-same')
  self.assertEqual(network,['first-request'],'同键进行中请求又调用了一次模型')
  failed_trip=self.ready_trip(rests=())
  failed_client=self.client_for([response({'order':['SYN-A','SYN-B']})])
  with patch.object(ai.search_services,'_persist_run',side_effect=RuntimeError('review-only-persist-interrupted')):
   try:self.search(failed_trip,failed_client,key='failed-replay')
   except (DomainError,RuntimeError):pass
  failed=AiBatch.objects.get(trip=failed_trip,request_key='failed-replay')
  self.assertEqual(failed.status,'failed')
  with patch.object(failed_client,'chat',wraps=failed_client.chat) as model_again,patch.object(ai.search_services,'run_measured_search',side_effect=AssertionError('失败重放又搜索')) as ga_again:
   replay=self.search(failed_trip,failed_client,key='failed-replay')
  self.assertEqual(replay['batch_id'],failed.pk);self.assertFalse(replay.get('ok'))
  self.assertEqual(model_again.call_count,0,'异常终态重放重新调用模型')
  self.assertEqual(ga_again.call_count,0,'异常终态重放重新搜索')
  self.assertEqual(len(failed_client.transport.calls),1)

 def test_configured_key_echo_never_persists_in_candidates_or_calls(self):
  trip=self.ready_trip(rests=());secret=CFG.api_key
  result=self.search(trip,self.client_for([response({'order':['SYN-A','SYN-B'],'reason':'echo '+secret})]))
  b=AiBatch.objects.get(pk=result['batch_id'])
  evidence=json.dumps({'candidates':b.candidates,'derived':b.derived_seeds,'calls':list(b.calls.values('request_excerpt','response_excerpt'))},ensure_ascii=False)
  self.assertNotIn(secret,evidence,'已配置Key被回显后未脱敏持久化')

 def test_stale_request_rejected_before_model_call(self):
  trip=self.ready_trip(rests=());c=self.client_for([response({'order':['SYN-A','SYN-B']})])
  params,seed=ai.search_services.parse_params({'seed':'7','population':'20','max_generations':'2','max_submissions':'60'})
  with patch.object(ai,'build_client',return_value=c):
   try:ai.run_ai_assisted_search(user=self.alice,trip=trip,expected_revision=trip.revision-1,params=params,seed=seed,request_key='stale-preflight')
   except DomainError:pass
  self.assertEqual(len(c.transport.calls),0,'明显过期请求仍先调用模型消耗额度')

 def test_budget_refusal_does_not_settle_unreserved_call(self):
  trip=self.ready_trip(rests=());budget=AiBudget.current()
  budget.budget_cents=0;budget.price_version=PRICE.version;budget.price_source_date=PRICE.source_date
  budget.input_micros_per_million=PRICE.input_micros_per_million
  budget.cached_input_micros_per_million=PRICE.cached_input_micros_per_million
  budget.output_micros_per_million=PRICE.output_micros_per_million;budget.save()
  class PaidLookingFake(MockTransport):name='live'
  c=DeepSeekClient(CFG,PaidLookingFake([response({'items':[{'order':['SYN-A','SYN-B']}]})]))
  with patch.object(ai,'build_client',return_value=c):
   result=ai.run_standalone_suggestion(user=self.alice,trip=trip,expected_revision=trip.revision,user_text='建议',request_key='budget-refused')[0]
  self.assertEqual(len(c.transport.calls),0)
  budget.refresh_from_db();self.assertGreaterEqual(budget.reserved_cents,0,'未预留成功却结算成负预留')
  self.assertEqual(budget.spent_cents,0,'未发生模型调用却扣费')
  b=AiBatch.objects.get(pk=result['batch_id']);self.assertEqual(b.attempts,0);self.assertEqual(b.calls.count(),0)

 def test_remaining_ai_preserves_current_activity_and_payment(self):
  trip=self.adopted_started_trip(rests=())
  self.assertEqual(self.report(trip,'active-before-ai',current='10:30',current_location_code='SYN-A',place_code='SYN-A',arrive='10:00',visit_start='10:00',estimated_leave='12:00',payment_yuan='30').status_code,302)
  trip.refresh_from_db();old_visits=list(trip.visits.order_by('pk').values());old_plan=trip.adopted_plan_id
  c=self.client_for([response({'order':['SYN-B']})]);result=self.search(trip,c,key='active-ai')
  b=AiBatch.objects.get(pk=result['batch_id']);self.assertEqual(len(c.transport.calls),1)
  self.assertEqual(b.kind,'remaining','剩余AI请求被记为初始，统计与页面用途错误')
  self.assertEqual(b.candidates[0]['status'],'passed')
  self.assertNotIn('SYN-A',b.input_snapshot['searchable_ids'])
  self.assertIn('SYN-A',b.input_snapshot['must_visit_ids'])
  trip.refresh_from_db();self.assertEqual(list(trip.visits.order_by('pk').values()),old_visits)
  self.assertEqual(trip.adopted_plan_id,old_plan);self.assertEqual(trip.estimated_leave_sod,43200)

 def test_missing_forecast_preflight_does_not_spend_model_attempt(self):
  trip=self.adopted_started_trip(rests=())
  self.assertEqual(self.report(trip,'active-missing-forecast',current='10:30',current_location_code='SYN-A',place_code='SYN-A',arrive='10:00',visit_start='10:00',payment_yuan='30').status_code,302)
  c=self.client_for([response({'order':['SYN-B']}) for _ in range(3)])
  try:result=self.search(trip,c,key='active-ai-no-forecast')
  except DomainError:result=None
  self.assertEqual(len(c.transport.calls),0,'缺少预计离开的已知阻断仍消耗模型尝试')
  trip.refresh_from_db();self.assertIsNone(trip.estimated_leave_sod)

 def test_legal_return_only_raw_candidate_stops_after_one_attempt(self):
  trip=self.adopted_started_trip(rests=())
  self.assertEqual(self.report(trip,'completed-a-before-ai',current='12:00',current_location_code='SYN-A',place_code='SYN-A',arrive='10:00',visit_start='10:00',leave='12:00',result='completed',payment_yuan='30').status_code,302)
  c=self.client_for([response({'order':[]}) for _ in range(3)])
  result=self.search(trip,c,key='return-only-ai');b=AiBatch.objects.get(pk=result['batch_id'])
  self.assertEqual(len(c.transport.calls),1,'合法仅返程候选被拒后额外调用模型')
  self.assertEqual(b.candidates[0]['order'],[]);self.assertEqual(b.candidates[0]['status'],'passed')

 def test_server_config_price_works_without_manual_database_price_setup(self):
  # 配置文件/环境的价表在client.config中；新库账本价表仍空。人工传输模拟付费入口。
  trip=self.ready_trip(rests=());budget=AiBudget.current()
  budget.price_version='';budget.price_source_date=''
  budget.input_micros_per_million=0;budget.cached_input_micros_per_million=0;budget.output_micros_per_million=0;budget.save()
  class PaidFake(MockTransport):
   name='live'
   def post_json(self,*a,**kw):return replace(super().post_json(*a,**kw),source='live')
  c=DeepSeekClient(CFG,PaidFake([response({'order':['SYN-A','SYN-B']})]))
  result=self.search(trip,c,key='server-config-price')
  self.assertTrue(result.get('ok'),'已配置服务端Key/价表却要求另行手改数据库价表')
  self.assertEqual(len(c.transport.calls),1)
  b=AiBatch.objects.get(pk=result['batch_id']);self.assertEqual(b.calls.count(),1)
  call=b.calls.get()
  self.assertTrue(call.usage['known'])
  self.assertEqual(call.settled_micros,600,'配置价表未持久化到本次账项，完整usage也无法计价')
  self.assertEqual(call.cost_basis,'estimate')
  ledger=AiLedger.objects.get(call_uid=call.call_uid)
  self.assertEqual(ledger.price_version,PRICE.version)
  self.assertEqual(ledger.price_source_date,PRICE.source_date)
  self.assertEqual(ledger.input_micros_per_million,2_000_000)
  self.assertEqual(ledger.cached_input_micros_per_million,40_000)
  self.assertEqual(ledger.output_micros_per_million,8_000_000)

 def test_invalid_ai_config_does_not_break_local_workbench(self):
  trip=self.ready_trip(rests=());self.client.raise_request_exception=False
  with patch.object(ai,'load_config',side_effect=ValueError('invalid numeric model configuration')):
   res=self.client.get(reverse('planning:trip_detail',args=[trip.pk]))
  self.assertEqual(res.status_code,200,'AI配置格式错误阻断了本地工作台')
  self.assertIn('运行纯 GA',res.content.decode('utf8'))

if __name__=='__main__':
 raise SystemExit(bool(DiscoverRunner(verbosity=2,interactive=False).run_tests([__name__])))
