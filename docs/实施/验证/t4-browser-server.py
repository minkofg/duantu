"""隔离浏览器服务器；测试进程内注入人工响应，不改生产代码。"""
import os,sys,json
from pathlib import Path
ROOT=Path(r'D:\ai\deepseek\毕业设计')
sys.path.insert(0,str(ROOT))
os.environ['DJANGO_SETTINGS_MODULE']='config.settings'
os.environ['DEEPSEEK_API_KEY']=''
os.environ['DEEPSEEK_CONFIG_PATH']=str(Path(__file__).with_name('NO-REAL-CONFIG-FOR-REVIEW.json'))
os.environ.pop('DEEPSEEK_PRICE_JSON',None)
from django.conf import settings
settings.DATABASES['default']['NAME']=ROOT/os.environ['T4_REVIEW_DB']
import django
django.setup()
from django.core.management import call_command
from django.contrib.auth.models import User
from planning import ai_services
from aiadapter import AiConfig,DeepSeekClient,PriceTable,MockTransport,MockResponse,HttpTransport
from aiadapter.errors import AiTimeout
def deny_network(*a,**kw):raise AssertionError('隔离浏览器禁止真实模型网络')
HttpTransport.post_json=deny_network
if os.environ.get('T4_REVIEW_MODE')=='mock':
 class FixtureTransport(MockTransport):
  def post_json(self,url,headers,payload,**kw):
   messages=payload['messages'];system=messages[0]['content'];user=messages[-1]['content']
   from planning.models import Trip
   trip=Trip.objects.order_by('-pk').first()
   order=['SYN-A','SYN-B']
   if trip and trip.status=='in_progress':
    visited=set(trip.visits.values_list('place__code',flat=True))
    if trip.current_activity_place_id:visited.add(trip.current_activity_place.code)
    order=[code for code in trip.current_condition.candidate_codes if code not in visited]
   if 'patch' in system:
    if '10月27' in user:d={'patch':{'date':'2026-10-27'},'questions':[],'reply':'人工响应：只变更日期'}
    elif '休息' in user:d={'patch':{'rest_intervals':[[43200,46800]]},'questions':[],'reply':'人工响应：只变更休息'}
    else:d={'patch':{'budget_cents':6000},'questions':[],'reply':'人工响应：只变更预算，其他不变'}
   elif 'items' in system:d={'items':[{'order':['SYN-A','SYN-B'],'reason':'人工建议一'},{'order':['SYN-A'],'reason':'人工建议二'}],'reply':'人工测试，不是实时DeepSeek'}
   else:d={'order':order,'reason':'人工测试候选，不是实时DeepSeek'}
   self.queue(MockResponse(body={'model':'deepseek-flash','choices':[{'finish_reason':'stop','message':{'content':json.dumps(d,ensure_ascii=False)}}],
    'usage':{'prompt_tokens':100,'prompt_cache_hit_tokens':0,'prompt_cache_miss_tokens':100,'completion_tokens':50,'total_tokens':150}}))
   return super().post_json(url,headers,payload,**kw)
 price=PriceTable(version='browser-review-only',source_date='2026-10-26',input_micros_per_million=2_000_000,cached_input_micros_per_million=40_000,output_micros_per_million=8_000_000)
 cfg=AiConfig(api_key='test-only-browser-key',price_table=price)
 ai_services.build_client=lambda **kw:DeepSeekClient(cfg,FixtureTransport())
call_command('migrate',interactive=False,verbosity=0)
call_command('import_synthetic_catalog',verbosity=0)
User.objects.create_superuser('browser_admin',password=os.environ['T4_REVIEW_ADMIN_PASSWORD'])
print('T4 isolated review ready: '+os.environ.get('T4_REVIEW_MODE','no-key'),flush=True)
call_command('runserver','127.0.0.1:8734',use_reloader=False)
