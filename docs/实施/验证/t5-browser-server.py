"""独立浏览器验收服务器；临时库与测试凭据，无真实AI/地图网络。"""
import os,sys,re,json,tempfile,io
from pathlib import Path
ROOT=Path(r'D:\ai\deepseek\毕业设计');sys.path.insert(0,str(ROOT))
os.environ['DJANGO_SETTINGS_MODULE']='config.settings'
os.environ['DEEPSEEK_API_KEY']='';os.environ.pop('DEEPSEEK_PRICE_JSON',None)
os.environ['DEEPSEEK_CONFIG_PATH']=str(ROOT/'review-NO-REAL-KEY.json')
os.environ['AMAP_CONFIG_PATH']=str(ROOT/'review-NO-REAL-AMAP.json')
if os.environ.get('T5_REVIEW_MAP_MODE')=='fake':
    map_temp=tempfile.TemporaryDirectory(prefix='t5-fake-map-')
    map_path=Path(map_temp.name)/'amap-fake.json'
    map_path.write_text(json.dumps({'js_api_key':'qa-public-js-key','js_security_code':'qa-private-security-sentinel',
        'web_service_key':'qa-private-web-sentinel','map_enabled':True,'web_service_enabled':False,
        'daily_web_service_limit':20,'allow_provider_storage':False,'storage_permission_reference':''}),encoding='utf8')
    os.environ['AMAP_CONFIG_PATH']=str(map_path)
db=os.environ['T5_REVIEW_DB']
if not re.fullmatch(r'browser_review_t5_\d+\.sqlite3',db):raise ValueError('invalid isolated DB name')
from django.conf import settings
settings.DATABASES['default']['NAME']=ROOT/db
import django;django.setup()
from django.core.management import call_command
from django.contrib.auth.models import User
from django.test import Client
from planning import testutils
from aiadapter import HttpTransport
def deny(*a,**k):raise AssertionError('No real model network in browser QA')
HttpTransport.post_json=deny
from maps import http as map_http
map_http.request_bytes=deny
call_command('migrate',interactive=False,verbosity=0)
testutils.import_catalog()
call_command('import_real_catalog',apply=True,stdout=io.StringIO(),verbosity=0)
alice,bob=testutils.make_users()
testutils.seed_candidates(alice)
User.objects.create_superuser('browser_admin',password=os.environ['T5_REVIEW_ADMIN_PASSWORD'])
c=Client();c.force_login(alice)
trip=testutils.ready_trip(c,alice,rests=())
print('T5-FIXTURE-'+json.dumps({'trip_id':trip.pk}),flush=True)
print('T5 isolated browser fixture ready',flush=True)
call_command('runserver','127.0.0.1:8735',use_reloader=False)
