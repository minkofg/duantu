"""验收侧仅启用在线显示及5次代理护栏；保留凭据/未知字段，不启用数据保存。"""
import json,os,uuid
from pathlib import Path
path=Path(r'D:\ai\deepseek\毕业设计\secrets\amap.json')
original=path.read_bytes();data=json.loads(original.decode('utf-8-sig'))
if not isinstance(data,dict):raise RuntimeError('配置必须为对象')
if not all(isinstance(data.get(k),str) and data[k].strip() for k in ('js_api_key','js_security_code','web_service_key')):
    raise RuntimeError('三项配置尚未完整，停止启用；不输出字段值')
if data.get('allow_provider_storage') or data.get('web_service_enabled'):
    raise RuntimeError('保存或后台开关超出本次预期，停止变更并核查')
updated=dict(data);updated['map_enabled']=True
try:limit=int(data.get('daily_web_service_limit') or 0)
except (TypeError,ValueError):raise RuntimeError('地图限额格式异常，未修改配置') from None
updated['daily_web_service_limit']=max(limit,5)
if updated!=data:
    temp=path.with_name('.amap-display-'+uuid.uuid4().hex+'.tmp')
    with temp.open('x',encoding='utf8') as stream:json.dump(updated,stream,ensure_ascii=False,indent=2)
    if path.read_bytes()!=original:
        temp.unlink();raise RuntimeError('配置被其他操作改变，未覆盖')
    os.replace(temp,path)
print(json.dumps({'map_enabled':True,'daily_web_service_limit':updated['daily_web_service_limit'],
    'web_service_enabled':False,'allow_provider_storage':False,
    'credentials_and_other_fields_unchanged':all(updated[k]==v for k,v in data.items() if k not in {'map_enabled','daily_web_service_limit'})}))
