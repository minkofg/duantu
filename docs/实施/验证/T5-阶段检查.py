"""T5独立阶段检查；独立子进程，原始日志及真实退出码。"""
import json,os,subprocess,sys
from pathlib import Path
ROOT=Path(r'D:\ai\deepseek\毕业设计');CANONICAL=Path(r'D:\ai\gpt-code\毕业设计')
PY=ROOT/'.venv/Scripts/python.exe';VERIFY=Path(__file__).parent;OUT=ROOT/'docs/实施/证据'
env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1','PYTHONUTF8':'1','DEEPSEEK_API_KEY':'',
     'DEEPSEEK_CONFIG_PATH':str(ROOT/'review-NO-REAL-KEY.json'),
     'AMAP_CONFIG_PATH':str(ROOT/'review-NO-REAL-AMAP.json')}
env.pop('DEEPSEEK_PRICE_JSON',None)
checks=[('T5业务边界',[str(VERIFY/'T5-独立业务探针.py')]),
 ('T5引用边界',[str(VERIFY/'T5-独立引用探针.py')]),
 ('T5公开版本一致性',[str(VERIFY/'T5-公开版本一致性探针.py')]),
 ('T5请求终态',[str(VERIFY/'T5-请求终态探针.py')]),
 ('T5完整草稿转换',[str(VERIFY/'T5-完整草稿转换探针.py')]),
 ('T5资料接入边界',[str(VERIFY/'T5-资料接入边界探针.py')]),
 ('T5跨进程确定性',[str(VERIFY/'T5-跨进程确定性探针.py')]),
 ('T5终态并发',[str(VERIFY/'T5-请求终态并发探针.py')]),
 ('T5审计并发',[str(VERIFY/'T5-审计并发探针.py')]),
 ('T1回归',['-m','unittest','discover','-s','tests','-t','.']),
 ('T2独立10探针',[str(VERIFY/'T2-独立探针.py')]),('T2尾项9探针',[str(VERIFY/'T2-尾项探针.py')]),
 ('T3核心8探针',[str(VERIFY/'T3-独立核心核验.py')]),('T3业务10探针',[str(VERIFY/'T3-独立业务探针.py')]),
 ('T4适配器14探针',[str(VERIFY/'T4-独立适配器探针.py')]),('T4业务22探针',[str(VERIFY/'T4-独立业务探针.py')]),
 ('T4预算2探针',[str(VERIFY/'T4-独立预算探针.py')]),('T4并发2探针',[str(VERIFY/'T4-独立并发探针.py')]),
 ('35组模拟脚本',['tools/check_ai_scripts.py']),('四小案例',['tools/check_search_cases.py']),
 ('配置',['manage.py','check']),('无遗漏迁移',['manage.py','makemigrations','--check','--dry-run']),
 ('干净迁移',['tools/check_clean_migrate.py']),('T0样例',['tools/check_synthetic_sample.py']),('依赖',['-m','pip','check'])]
results=[]
prefix=env.get('T5_REVIEW_PREFIX','T5-编排')
for name,args in checks:
    command=[str(PY),'-B','-X','utf8',*args];path=OUT/f'{prefix}{name}.txt'
    with path.open('w',encoding='utf8') as log:
        log.write(json.dumps(command,ensure_ascii=False)+'\n');log.flush()
        done=subprocess.run(command,cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,env=env)
    item={'name':name,'exit_code':done.returncode,'log':str(path)};results.append(item)
    print(json.dumps(item,ensure_ascii=False),flush=True)
(OUT/f'{prefix}阶段检查汇总.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf8')
raise SystemExit(any(x['exit_code'] for x in results))
