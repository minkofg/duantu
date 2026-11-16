"""本机演示库升级前备份与业务数量/预算核对；不读取密钥或调用外部服务。"""
import os,sys,json,sqlite3
from pathlib import Path
from datetime import datetime,timezone
ROOT=Path(r'D:\ai\deepseek\毕业设计');sys.path.insert(0,str(ROOT));db=ROOT/'db.sqlite3'
if not db.is_file():raise RuntimeError('既有演示库不存在，禁止新建替代')
def counts(c):
    tables={r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    names=['auth_user','planning_trip','planning_conditionversion','planning_planversion','planning_preview',
           'planning_aibatch','planning_aicall','planning_searchrun','planning_ailedger',
           'sharing_publicroute','sharing_publicrouteversion','sharing_publicroutecomment','sharing_reviewlog']
    names.extend(sorted(t for t in tables if t.startswith('execution_') and t.isidentifier()))
    return {t:c.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] for t in names if t in tables}
def budget(c):
    return c.execute('SELECT budget_micros,reserved_micros,spent_micros FROM planning_aibudget WHERE id=1').fetchone()
stamp=datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-UTC')
backup=ROOT/'backups'/f'T5-before-local-start-{stamp}.sqlite3'
with sqlite3.connect(db) as source:
    before=counts(source);money_before=budget(source)
    if source.execute("SELECT COUNT(*) FROM planning_aibatch WHERE status='processing'").fetchone()[0]:
        raise RuntimeError('有尚在处理的AI批次，停止升级')
    if source.execute("SELECT COUNT(*) FROM planning_generationrequest WHERE status='processing'").fetchone()[0]:
        raise RuntimeError('有尚在处理的生成请求，停止升级')
    with sqlite3.connect(backup) as destination:source.backup(destination)
os.environ['DJANGO_SETTINGS_MODULE']='config.settings'
os.environ['DEEPSEEK_API_KEY']='';os.environ['DEEPSEEK_CONFIG_PATH']=str(ROOT/'review-NO-REAL-KEY.json')
os.environ['AMAP_CONFIG_PATH']=str(ROOT/'review-NO-REAL-AMAP.json');os.environ.pop('DEEPSEEK_PRICE_JSON',None)
import django;django.setup()
from django.core.management import call_command
call_command('migrate',interactive=False,verbosity=1)
with sqlite3.connect(db) as c:after=counts(c);money_after=budget(c)
same=before==after and money_before==money_after
result={'time_utc':datetime.now(timezone.utc).isoformat(),'backup':str(backup),'before':before,'after':after,
        'budget_before':money_before,'budget_after':money_after,'business_unchanged':same,
        'real_model_calls_by_this_check':0,'real_map_calls_by_this_check':0}
(ROOT/'docs/实施/证据/T5-本机升级核验.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
print(json.dumps(result,ensure_ascii=False,indent=2))
if not same:raise RuntimeError('业务数量或预算变化，停止启动并核查')
