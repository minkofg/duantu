"""只读演示库中T3/T4旧运行输入，在内存重放；不写主库、不读真实密钥。"""
import os,sys,json,sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
ROOT=Path(r'D:\ai\deepseek\毕业设计');sys.path.insert(0,str(ROOT))
os.environ['DJANGO_SETTINGS_MODULE']='config.settings'
os.environ['DEEPSEEK_API_KEY']='';os.environ['DEEPSEEK_CONFIG_PATH']=str(ROOT/'review-NO-REAL-KEY.json')
os.environ['AMAP_CONFIG_PATH']=str(ROOT/'review-NO-REAL-AMAP.json');os.environ.pop('DEEPSEEK_PRICE_JSON',None)
import django;django.setup()
from planning import search_services,calc_adapter
from aiadapter import HttpTransport
from maps import http as map_http
from routesearch import ALGORITHM_VERSION
def deny(*a,**k):raise AssertionError('历史兼容验证不允许网络或读取当前核算依据')
HttpTransport.post_json=deny;map_http.request_bytes=deny
with sqlite3.connect((ROOT/'db.sqlite3').as_uri()+'?mode=ro',uri=True) as c:
    rows=c.execute("SELECT id,input_snapshot,params,seed,best_order,counts,status,algorithm_version FROM planning_searchrun WHERE input_snapshot!='{}' ORDER BY id").fetchall()
results=[]
with patch.object(calc_adapter,'build_snapshot',side_effect=deny),patch.object(calc_adapter,'build_execution',side_effect=deny):
    for ident,snapshot,params,seed,order,counts,status,algorithm in rows:
        run=SimpleNamespace(has_replay_basis=True,input_snapshot=json.loads(snapshot),params=json.loads(params),
            seed=seed,best_order=json.loads(order),counts=json.loads(counts),status=status,algorithm_version=algorithm)
        replay=search_services.replay_search_run(run=run)
        results.append({'run_id':ident,'snapshot_compatible':True,'recorded_algorithm':algorithm,
            'replay_algorithm':ALGORITHM_VERSION,'exact_comparison_required':algorithm==ALGORITHM_VERSION,
            'legacy_note':'' if algorithm==ALGORITHM_VERSION else '旧算法未记录Python hash seed，当前版本重放仅供参考，不能保证旧计数精确复现',
            'matches_route':replay['matches_route'],'matches_status':replay['matches_status'],
            'counts_match':all(replay['counts_match'].values()),'counts_match_by_field':replay['counts_match'],
            'recorded_counts':run.counts,'replay_counts':replay['replay_counts'],
            'wall_clock_triggered':replay['wall_clock_triggered']})
passed=bool(results) and all(r['snapshot_compatible'] and (not r['exact_comparison_required'] or
    (r['matches_route'] and r['matches_status'] and r['counts_match'])) for r in results)
print(json.dumps({'passed':passed,'read_only_database':True,'model_calls':0,'map_calls':0,'runs':results},ensure_ascii=False))
raise SystemExit(not passed)
