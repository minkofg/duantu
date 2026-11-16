"""独立微额与重复结算核验；人工费用数字，不联网。"""
import os,sys
from pathlib import Path
ROOT=Path(r'D:\ai\deepseek\毕业设计');sys.path.insert(0,str(ROOT))
os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings')
os.environ['DEEPSEEK_API_KEY']=''
os.environ['DEEPSEEK_CONFIG_PATH']=str(ROOT/'review-NO-REAL-KEY.json')
os.environ.pop('DEEPSEEK_PRICE_JSON',None)
import django;django.setup()
from django.conf import settings
settings.DATABASES['default']['TEST']['NAME']=ROOT/'review_t4_budget.sqlite3'
from django.test import TestCase
from django.test.runner import DiscoverRunner
from planning.models import AiBudget
from planning import ai_budget

class BudgetBoundaryTests(TestCase):
 def setUp(self):
  b=AiBudget.current();b.price_version='review-peak';b.price_source_date='2026-10-26'
  b.input_micros_per_million=2_000_000;b.cached_input_micros_per_million=40_000;b.output_micros_per_million=8_000_000;b.save()
 def reservation(self):return ai_budget.estimate_reservation(budget=AiBudget.current(),input_token_upper_bound=1,max_output_tokens=1)
 def test_same_reservation_settles_once(self):
  r=self.reservation();self.assertTrue(ai_budget.reserve(r))
  ai_budget.settle(reservation=r,actual_micros=10)
  first=AiBudget.current();fields=('reserved_micros','spent_micros') if hasattr(first,'spent_micros') else ('reserved_cents','spent_cents')
  old=tuple(getattr(first,x) for x in fields)
  try:ai_budget.settle(reservation=r,actual_micros=10)
  except Exception:pass  # 安全拒绝重复结算也可，但状态不得二次改变。
  second=AiBudget.current()
  self.assertEqual(tuple(getattr(second,x) for x in fields),old,'重复结算再次释放预留或扣款')
  self.assertGreaterEqual(second.reserved_cents,0)
 def test_tiny_costs_are_aggregated_before_cent_rounding(self):
  # 100次 * (1输入*2+1输出*8)微元 = 1000微元 = 0.001元；整分显示最多1分。
  for _ in range(100):
   r=self.reservation();self.assertTrue(ai_budget.reserve(r));ai_budget.settle(reservation=r,actual_micros=10)
  self.assertLessEqual(AiBudget.current().spent_cents,1,'逐调用整分取整夸大微额成本100倍')
  if hasattr(AiBudget.current(),'spent_micros'):
   self.assertEqual(AiBudget.current().spent_micros,1000,'100笔微额必须精确累计为1000微元')
if __name__=='__main__':raise SystemExit(bool(DiscoverRunner(verbosity=2,interactive=False).run_tests([__name__])))
