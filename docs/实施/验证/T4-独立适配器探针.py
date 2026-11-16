"""Codex独立边界探针。全部为人工响应，无网络、无真实Key。"""
import sys, json, unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(r'D:\ai\deepseek\毕业设计')
sys.path.insert(0,str(ROOT))
from aiadapter.config import AiConfig,PriceTable
from aiadapter.client import DeepSeekClient,parse_chat_body
from aiadapter.transport import MockTransport,MockResponse,HttpTransport
from aiadapter.errors import AiTimeout
from aiadapter.schema import parse_condition_patch

PRICE=PriceTable(version='review-20261026-peak',source_date='2026-10-26',
 input_micros_per_million=2_000_000,cached_input_micros_per_million=40_000,
 output_micros_per_million=8_000_000)

def body(content='{"order":["SYN-A"]}',**extra):
 d={'model':'deepseek-flash','choices':[{'finish_reason':'stop','message':{'content':content}}],
 'usage':{'prompt_tokens':100,'prompt_cache_hit_tokens':20,'prompt_cache_miss_tokens':80,
          'completion_tokens':50,'total_tokens':150}}
 d.update(extra);return d

class AdapterBoundaryTests(unittest.TestCase):
 def test_no_key_blocks_live_transport_without_network(self):
  class Never:
   name='live'
   def post_json(self,*a,**kw):raise AssertionError('无Key仍发起网络')
  result=DeepSeekClient(AiConfig(api_key='',price_table=PRICE),Never()).chat(stage='candidate',user_text='规划')
  self.assertFalse(result.ok)
  self.assertEqual(result.error_code,'AI_NO_KEY')

 def test_outbound_json_is_bounded_and_non_thinking(self):
  t=MockTransport([MockResponse(body=body())])
  result=DeepSeekClient(AiConfig(api_key='test-only-review-key',price_table=PRICE),t).chat(stage='candidate',user_text='规划')
  self.assertTrue(result.ok)
  p=t.calls[0]['payload']
  self.assertEqual(p['model'],'deepseek-flash','默认仍使用未核实旧模型名')
  self.assertEqual(p['response_format'],{'type':'json_object'})
  self.assertTrue(p.get('thinking',{}).get('type')=='disabled' or p.get('reasoning_effort')=='none','默认思考会产生非预期输出与费用')
  self.assertLessEqual(p['max_tokens'],2048)
  self.assertFalse(p['stream'])

 def test_length_finish_is_not_accepted_as_complete_candidate(self):
  d=body();d['choices'][0]['finish_reason']='length'
  t=MockTransport([MockResponse(body=d)])
  result=DeepSeekClient(AiConfig(price_table=PRICE),t).chat(stage='candidate',user_text='规划')
  self.assertFalse(result.ok,'截断结束被当作完整成功响应')

 def test_aborted_finish_is_not_accepted(self):
  d=body();d['choices'][0]['finish_reason']='aborted'
  result=DeepSeekClient(AiConfig(price_table=PRICE),MockTransport([MockResponse(body=d)])).chat(stage='candidate',user_text='规划')
  self.assertFalse(result.ok,'已中断响应仍当成功候选')

 def test_negative_usage_is_unknown_or_rejected(self):
  d=body();d['usage']['completion_tokens']=-50;d['usage']['total_tokens']=50
  parsed,error=parse_chat_body(json.dumps(d))
  self.assertTrue(error is not None or not parsed['usage'].known,'负token被接受会低估费用')

 def test_cache_usage_cannot_exceed_prompt(self):
  d=body();d['usage']['prompt_cache_hit_tokens']=101;d['usage']['prompt_cache_miss_tokens']=-1
  parsed,error=parse_chat_body(json.dumps(d))
  self.assertTrue(error is not None or not parsed['usage'].known,'缓存命中大于输入被当合法usage')

 def test_inconsistent_usage_is_unknown_or_rejected(self):
  d=body();d['usage']['prompt_cache_miss_tokens']=99
  parsed,error=parse_chat_body(json.dumps(d))
  self.assertTrue(error is not None or not parsed['usage'].known,'缓存分项不等于输入仍被结算')

 def test_missing_usage_is_unknown(self):
  d=body();del d['usage']
  parsed,error=parse_chat_body(json.dumps(d))
  self.assertIsNone(error)
  self.assertFalse(parsed['usage'].known)
  self.assertIsNone(parsed['usage'].completion_tokens)

 def test_micro_price_matches_independent_arithmetic(self):
  # 80*2 + 20*.04 + 50*8 = 560.8 微元，向上取整561。
  self.assertEqual(PRICE.estimate_micros(prompt_tokens=100,cached_tokens=20,completion_tokens=50),561)
  self.assertEqual(PRICE.estimate_micros(prompt_tokens=1,cached_tokens=0,completion_tokens=1),10)

 def test_invalid_calendar_date_rejected(self):
  with self.assertRaises(Exception):
   parse_condition_patch({'patch':{'date':'2026-02-30'}},allowed_ids={'SYN-O0','SYN-A'})

 def test_zero_and_omitted_fields_distinguished(self):
  parsed=parse_condition_patch({'patch':{'budget_cents':0,'must_visit':[]}},allowed_ids={'SYN-O0','SYN-A'})
  self.assertEqual(parsed.patch['budget_cents'],0)
  self.assertEqual(parsed.patch['must_visit'],[])
  self.assertNotIn('candidates',parsed.patch)

 def test_real_http_path_uses_supported_stdlib_opener_signature(self):
  # 与本机urllib.request.OpenerDirector.open一致；没有context关键字参数。
  class Reply:
   headers={}
   def __init__(self):self.reads=0
   def __enter__(self):return self
   def __exit__(self,*a):pass
   def getcode(self):return 200
   def read(self,n):
    self.reads+=1;return b'{"ok":true}' if self.reads==1 else b''
  class StrictOpener:
   def open(self,fullurl,data=None,timeout=None):return Reply()
  with patch('aiadapter.transport.urllib.request.build_opener',return_value=StrictOpener()):
   result=HttpTransport().post_json('https://api.deepseek.com/chat/completions',{}, {'model':'deepseek-flash'},timeout=1,max_bytes=1024,connect_timeout=.5)
  self.assertEqual(result.status_code,200);self.assertEqual(result.body_text,'{"ok":true}')

 def test_late_eof_does_not_return_success_after_total_deadline(self):
  clock=[0.0]
  class LateEOF:
   headers={}
   def __enter__(self):return self
   def __exit__(self,*a):pass
   def getcode(self):return 200
   def read(self,n):clock[0]=2.0;return b''
  class StrictOpener:
   def open(self,fullurl,data=None,timeout=None):return LateEOF()
  with patch('aiadapter.transport.urllib.request.build_opener',return_value=StrictOpener()),patch('aiadapter.transport.time.monotonic',side_effect=lambda:clock[0]):
   with self.assertRaises(AiTimeout):
    HttpTransport().post_json('https://api.deepseek.com/chat/completions',{}, {},timeout=1,max_bytes=1024,connect_timeout=.5)

 def test_config_repr_and_safe_summary_do_not_expose_key(self):
  secret='test-only-sensitive-config-repr-20261026'
  cfg=AiConfig(api_key=secret,price_table=PRICE)
  self.assertNotIn(secret,repr(cfg),'Django错误上下文中的配置repr可暴露Key')
  self.assertNotIn(secret,json.dumps(cfg.safe_summary(),ensure_ascii=False))

if __name__=='__main__':unittest.main(verbosity=2)
