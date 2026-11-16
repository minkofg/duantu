"""仅把本次验证草稿已保存的总计时同步到展示字段，不调用模型、不动费用。"""
import os,sys,json
from pathlib import Path
ROOT=Path(r'D:\ai\deepseek\毕业设计');sys.path.insert(0,str(ROOT))
os.environ['DJANGO_SETTINGS_MODULE']='config.settings'
os.environ['DEEPSEEK_API_KEY']=''
os.environ['DEEPSEEK_CONFIG_PATH']=str(ROOT/'review-NO-REAL-KEY.json')
import django;django.setup()
from django.db import transaction
from planning.models import Trip,AiBatch,AiCall,AiBudget
out=ROOT/'docs/实施/证据'
keys=['codex-t4-live-20261026-'+x+'-v1' for x in ('clarify','search','suggest')]
trip=Trip.objects.get(pk=21,owner__username='t2_admin_1025150006')
assert trip.name=='T4真实连通验收（合成资料/20261026）'
with transaction.atomic():
 budget_before=list(AiBudget.objects.values('budget_micros','reserved_micros','spent_micros'))
 calls_before=list(AiCall.objects.filter(batch__trip=trip).order_by('pk').values('id','source','settled_micros','cost_basis','call_uid','usage'))
 before=[];after=[]
 for batch in AiBatch.objects.filter(trip=trip,request_key__in=keys).order_by('pk'):
  before.append({'id':batch.pk,'kind':batch.kind,'duration_ms':batch.duration_ms,'timing':batch.timing})
  total=batch.timing.get('total_ms')
  assert isinstance(total,int) and not isinstance(total,bool) and total>=0
  if batch.duration_ms==0 and total>0:AiBatch.objects.filter(pk=batch.pk,duration_ms=0).update(duration_ms=total)
  batch.refresh_from_db();assert batch.duration_ms==total
  after.append({'id':batch.pk,'kind':batch.kind,'duration_ms':batch.duration_ms,'timing':batch.timing})
 assert len(before)==3
 assert calls_before==list(AiCall.objects.filter(batch__trip=trip).order_by('pk').values('id','source','settled_micros','cost_basis','call_uid','usage'))
 assert budget_before==list(AiBudget.objects.values('budget_micros','reserved_micros','spent_micros'))
evidence={'trip_id':trip.pk,'before':before,'after':after,'budget_and_calls_unchanged':True,'model_calls_added':0}
(out/'T4-真实批次计时同步.json').write_text(json.dumps(evidence,ensure_ascii=False,indent=2),encoding='utf8')
report_path=out/'T4-真实连通.json'
report=json.loads(report_path.read_text(encoding='utf8'))
original=out/'T4-真实连通-计时同步前.json'
if not original.exists():original.write_text(report_path.read_text(encoding='utf8'),encoding='utf8')
for row in after:
 for stage in report['stages'].values():
  if stage.get('id')==row['id']:stage['duration_ms']=row['duration_ms']
report['timing_display_synced_from_original']=True
report_path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
print(json.dumps(evidence,ensure_ascii=False))
