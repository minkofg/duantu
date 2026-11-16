"""真实文件SQLite + 两个HTTP客户端 + 人工传输；无真实网络/Key。"""
import os,sys,json,threading
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch
ROOT=Path(r'D:\ai\deepseek\毕业设计');sys.path.insert(0,str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')
os.environ['DEEPSEEK_API_KEY']=''
os.environ['DEEPSEEK_CONFIG_PATH']=str(ROOT/'review-NO-REAL-KEY.json')
os.environ.pop('DEEPSEEK_PRICE_JSON',None)
import django;django.setup()
from django.conf import settings
settings.DATABASES['default']['TEST']['NAME']=ROOT/'review_t4_concurrent.sqlite3'
from django.test import TransactionTestCase,Client
from django.test.runner import DiscoverRunner
from django.db import connections
from django.urls import reverse
from planning.testutils import import_catalog,make_users,seed_candidates,ready_trip
from planning import ai_services
from planning.models import AiBudget,AiCall
from aiadapter import AiConfig,PriceTable,DeepSeekClient,MockTransport,MockResponse

PRICE=PriceTable(version='review-peak',source_date='2026-10-26',input_micros_per_million=2_000_000,cached_input_micros_per_million=40_000,output_micros_per_million=8_000_000)
CFG=AiConfig(api_key='test-only-race-key',model_id='deepseek-flash',price_table=PRICE)
RESPONSE=MockResponse(body={'model':'deepseek-flash','choices':[{'finish_reason':'stop','message':{'content':'{"order":["SYN-A","SYN-B"]}'}}],
 'usage':{'prompt_tokens':100,'prompt_cache_hit_tokens':0,'prompt_cache_miss_tokens':100,'completion_tokens':50,'total_tokens':150}})

class HeldTransport(MockTransport):
 def __init__(self,live=False):
  super().__init__([RESPONSE]*4);self.entered=threading.Event();self.release=threading.Event();self.starts=[];self.lock=threading.Lock()
  if live:self.name='live'
 def post_json(self,*args,**kw):
  with self.lock:self.starts.append(threading.current_thread().name);ordinal=len(self.starts)
  if ordinal==1:
   self.entered.set()
   if not self.release.wait(10):raise AssertionError('测试响应等待超时')
  result=super().post_json(*args,**kw)
  return replace(result,source='live') if self.name=='live' else result

class ConcurrentAiTests(TransactionTestCase):
 def setUp(self):
  import_catalog();self.alice,self.bob=make_users();seed_candidates(self.alice)
  self.http=Client();self.http.force_login(self.alice)
  self.trip=ready_trip(self.http,self.alice,rests=());self.trip.refresh_from_db()
  b=AiBudget.current();b.price_version=PRICE.version;b.price_source_date=PRICE.source_date
  b.input_micros_per_million=PRICE.input_micros_per_million;b.cached_input_micros_per_million=PRICE.cached_input_micros_per_million;b.output_micros_per_million=PRICE.output_micros_per_million;b.save()
 def request(self,trip,key,out,label):
  connections.close_all()
  try:
   c=Client(raise_request_exception=False);c.cookies=self.http.cookies.copy()
   p={'expected_revision':trip.revision,'request_key':key,'seed':7,'population':20,'max_generations':2,'max_submissions':60,'wall_clock_limit_seconds':20}
   out[label]=c.post(reverse('planning:ai_search',args=[trip.pk]),p).status_code
  except Exception as e:out[label]=type(e).__name__
  finally:connections.close_all()
 def run_pair(self,transport,trip2,key1,key2,limit_to_held=False):
  out={};client=DeepSeekClient(CFG,transport)
  with patch.object(ai_services,'build_client',return_value=client):
   first=threading.Thread(target=self.request,args=(self.trip,key1,out,'first'),name='first-http')
   second=threading.Thread(target=self.request,args=(trip2,key2,out,'second'),name='second-http')
   first.start()
   try:
    self.assertTrue(transport.entered.wait(5),'首请求未进入人工响应')
    if limit_to_held:
     b=AiBudget.current()
     if hasattr(b,'reserved_micros'):
      self.assertGreater(b.reserved_micros,0,'付费调用开始前未预留额度')
      b.budget_micros=b.reserved_micros;b.save(update_fields=['budget_micros'])
     else:
      self.assertGreater(b.reserved_cents,0,'付费调用开始前未预留额度')
      b.budget_cents=b.reserved_cents;b.save(update_fields=['budget_cents'])
    second.start();second.join(5)
    self.assertFalse(second.is_alive(),'第二个请求没有及时返回处理中/预算拒绝')
   finally:
    transport.release.set();first.join(8)
    if second.ident:second.join(8)
   self.assertFalse(first.is_alive());self.assertFalse(second.is_alive())
  self.assertTrue(all(isinstance(v,int) and v<500 for v in out.values()),repr(out))
  return out
 def test_same_key_two_http_requests_start_one_model_call(self):
  transport=HeldTransport();out=self.run_pair(transport,self.trip,'same-http-key','same-http-key')
  self.assertEqual(len(transport.starts),1,'同键HTTP并发重复调用模型：'+repr(out))
  self.assertEqual(AiCall.objects.count(),1)
 def test_global_budget_reserved_before_second_trip_can_call(self):
  other=ready_trip(self.http,self.alice,rests=());other.refresh_from_db()
  transport=HeldTransport(live=True);self.run_pair(transport,other,'budget-first','budget-second',limit_to_held=True)
  self.assertEqual(len(transport.starts),1,'首请求持有预算期间第二个行程仍调用模型')
  b=AiBudget.current();self.assertGreaterEqual(b.reserved_cents,0);self.assertGreaterEqual(b.spent_cents,0)
  self.assertLessEqual(b.reserved_cents+b.spent_cents,b.budget_cents)
  if hasattr(b,'reserved_micros'):self.assertLessEqual(b.reserved_micros+b.spent_micros,b.budget_micros)

if __name__=='__main__':raise SystemExit(bool(DiscoverRunner(verbosity=2,interactive=False).run_tests([__name__])))
