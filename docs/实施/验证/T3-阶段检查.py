"""编排阶段检查：逐项保留命令、日志和退出码。"""
import json,os,subprocess,sys
from pathlib import Path
ROOT=Path(r'D:\ai\deepseek\毕业设计')
CANONICAL=Path(r'D:\ai\gpt-code\毕业设计')
PY=ROOT/'.venv/Scripts/python.exe'
OUT=ROOT/'docs/实施/证据'
checks=[
 ('T2独立10探针',[str(CANONICAL/'docs/实施/验证/T2-独立探针.py')]),
 ('T2尾项9探针',[str(CANONICAL/'docs/实施/验证/T2-尾项探针.py')]),
 ('四小案例',['tools/check_search_cases.py']),
 ('开发时间测量',['tools/check_search_timing.py']),
 ('配置',['manage.py','check']),
 ('无遗漏迁移',['manage.py','makemigrations','--check','--dry-run']),
 ('干净迁移',['tools/check_clean_migrate.py']),
 ('T0样例',['tools/check_synthetic_sample.py']),
 ('依赖',['-m','pip','check']),
]
results=[]
for name,args in checks:
    command=[str(PY),'-B','-X','utf8',*args]
    path=OUT/f'T3-编排最终{name}.txt'
    with path.open('w',encoding='utf-8') as log:
        log.write(json.dumps(command,ensure_ascii=False)+'\n');log.flush()
        done=subprocess.run(command,cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1'})
    results.append({'name':name,'exit_code':done.returncode,'log':str(path)})
    print(json.dumps(results[-1],ensure_ascii=False),flush=True)
(OUT/'T3-编排阶段检查汇总.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
sys.exit(any(r['exit_code'] for r in results))
