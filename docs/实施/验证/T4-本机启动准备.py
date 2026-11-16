"""本机演示库备份、迁移与数量核对，不读口令、不调用模型。"""
import os,sys,json,sqlite3
from pathlib import Path
from datetime import datetime,timezone
ROOT=Path(r'D:\ai\deepseek\毕业设计');sys.path.insert(0,str(ROOT))
DB=ROOT/'db.sqlite3'
if not DB.is_file():raise RuntimeError('既有演示库不存在，停止，避免新建空库')
def counts(connection):
 tables={x[0] for x in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
 wanted=['auth_user','planning_trip','planning_conditionversion','planning_planversion','planning_preview','planning_aibatch','planning_aicall','planning_searchrun','planning_ailedger']
 wanted.extend(sorted(x for x in tables if x.startswith('execution_') and x.isidentifier()))
 return {name:connection.execute(f'SELECT COUNT(*) FROM {name}').fetchone()[0] for name in wanted if name in tables}
stamp=datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-UTC')
backup=ROOT/'backups'/f'T4-before-final-start-{stamp}.sqlite3'
with sqlite3.connect(DB) as source:
 before=counts(source)
 with sqlite3.connect(backup) as destination:source.backup(destination)
os.environ['DJANGO_SETTINGS_MODULE']='config.settings'
os.environ['DEEPSEEK_API_KEY']=''
os.environ['DEEPSEEK_CONFIG_PATH']=str(ROOT/'review-NO-REAL-KEY.json')
os.environ.pop('DEEPSEEK_PRICE_JSON',None)
import django;django.setup()
from django.core.management import call_command
call_command('migrate',interactive=False,verbosity=1)
with sqlite3.connect(DB) as connection:
 after=counts(connection)
 live=connection.execute("SELECT COUNT(*) FROM planning_aicall WHERE source='live'").fetchone()[0]
 budget=connection.execute('SELECT budget_micros,reserved_micros,spent_micros FROM planning_aibudget WHERE id=1').fetchone()
result={'time_utc':datetime.now(timezone.utc).isoformat(),'database':str(DB),'backup':str(backup),'before':before,'after':after,'counts_unchanged':before==after,'recorded_live_calls':live,'budget_micros':list(budget) if budget else None,'real_model_calls_by_orchestrator':0}
(ROOT/'docs/实施/证据/T4-本机升级核验.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
print(json.dumps(result,ensure_ascii=False,indent=2))
if before!=after:raise RuntimeError('迁移前后业务数量变化，请核查，停止启站')
