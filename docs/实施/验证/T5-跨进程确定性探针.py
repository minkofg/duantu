"""同一随机种子跨Python hash seed应得到同一选择位轨迹；不访问数据库/网络。"""
import os,sys,json,hashlib,subprocess
from pathlib import Path
ROOT=Path(r'D:\ai\deepseek\毕业设计')
if '--case' in sys.argv:
    sys.path.insert(0,str(ROOT));import random
    from routesearch.model import Individual
    from routesearch.operators import blend_selection
    codes=tuple(f'QA-{i:02}' for i in range(24))
    first=Individual(permutation=codes,selected=frozenset(codes[::2]))
    second=Individual(permutation=tuple(reversed(codes)),selected=frozenset(codes[1::2]))
    rng=random.Random(197)
    print(json.dumps([sorted(blend_selection(rng,first,second)) for _ in range(16)]));raise SystemExit(0)
results=[]
for hash_seed in ['1','2','7']:
    env={**os.environ,'PYTHONHASHSEED':hash_seed,'PYTHONDONTWRITEBYTECODE':'1','DEEPSEEK_API_KEY':'',
         'DEEPSEEK_CONFIG_PATH':str(ROOT/'review-NO-REAL-KEY.json'),'AMAP_CONFIG_PATH':str(ROOT/'review-NO-REAL-AMAP.json')}
    raw=subprocess.check_output([sys.executable,'-B','-X','utf8',str(Path(__file__)),'--case'],env=env,cwd=ROOT)
    canonical=json.dumps(json.loads(raw),sort_keys=True,separators=(',',':')).encode()
    results.append({'python_hash_seed':hash_seed,'trace_sha256':hashlib.sha256(canonical).hexdigest()})
passed=len({r['trace_sha256'] for r in results})==1
print(json.dumps({'passed':passed,'database_access':False,'network_access':False,'results':results}))
raise SystemExit(not passed)
