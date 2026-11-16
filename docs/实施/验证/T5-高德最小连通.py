"""单次官方示例参数连通，不留路线响应、不重试、不购买服务。"""
import json,ssl,sys,urllib.request,urllib.parse,re
from pathlib import Path
from datetime import datetime,timezone
ROOT=Path(r'D:\ai\deepseek\毕业设计')
OUT=ROOT/'docs/实施/证据/T5-高德最小连通.json'
if OUT.exists():
 print(OUT.read_text(encoding='utf8'));sys.exit(0)
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*a,**kw):raise RuntimeError('redirect_refused')
result={'checked_utc':datetime.now(timezone.utc).isoformat(),'service':'AMap WebService driving v3','request_limit':1,
 'sample_source':'https://lbs.amap.com/api/webservice/guide/api/direction','sample':'官方文档北京示例参数，不是本系统景点或用户位置',
 'provider_route_data_saved':False,'config_switches_changed':False,'billing_account_debit_verified':False}
try:
 config=json.loads((ROOT/'secrets/amap.json').read_text(encoding='utf-8-sig'))
 key=config.get('web_service_key','')
 if not isinstance(key,str) or not key.strip():raise ValueError('missing_key')
 params={'key':key.strip(),'origin':'116.481028,39.989643','destination':'116.465302,40.004717','extensions':'base','strategy':'0','output':'JSON'}
 opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),urllib.request.HTTPSHandler(context=ssl.create_default_context()),NoRedirect())
 result['request_attempted']=True
 OUT.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
 request=urllib.request.Request('https://restapi.amap.com/v3/direction/driving?'+urllib.parse.urlencode(params),headers={'User-Agent':'Graduation-map-connectivity-check/1.0'})
 with opener.open(request,timeout=10) as response:
  raw=response.read(512*1024+1);result['http_status']=response.status
 if len(raw)>512*1024:raise ValueError('response_limit')
 data=json.loads(raw)
 code=str(data.get('infocode',''))
 result['infocode']=code if re.fullmatch(r'[0-9]{1,10}',code) else 'unrecognized'
 result['provider_status']=str(data.get('status',''))[:1]
 result['route_available']=bool(data.get('route',{}).get('paths'))
 result['passed']=result['http_status']==200 and result['provider_status']=='1' and result['route_available']
except Exception as exc:
 result['passed']=False;result['error_type']=type(exc).__name__
text=json.dumps(result,ensure_ascii=False,indent=2)
for field in ('web_service_key','js_api_key','js_security_code'):
 value=locals().get('config',{}).get(field,'')
 if isinstance(value,str) and value and value in text:raise RuntimeError('credential_echo_detected')
OUT.write_text(text,encoding='utf8');print(text)
if not result.get('passed'):sys.exit(1)
