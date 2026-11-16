"""只读原批次，标准库后处理；JSON stdout由generate.ps1写入本输出目录。"""
import csv, io, json, statistics
from collections import Counter
from pathlib import Path
BATCH = Path(r'D:\ai\deepseek\毕业设计\docs\实施\证据\T6-真实资料正式实验\realdata-formal-20261102T203912-069b98')
DOC = Path(r'D:\ai\gpt-code\毕业设计\docs\实施')
files = {}
def read(name): return json.loads((BATCH/name).read_text(encoding='utf-8-sig'))
def lines(name): return [(i,json.loads(l)) for i,l in enumerate((BATCH/name).read_text(encoding='utf-8-sig').splitlines(),1) if l.strip()]
def dump(v): return json.dumps(v,ensure_ascii=False,indent=2)
def csvout(name, rows):
    out=io.StringIO(newline=''); w=csv.DictWriter(out,fieldnames=list(rows[0]));w.writeheader()
    for row in rows:
        w.writerow({k: 'null' if v is None else json.dumps(v,ensure_ascii=False) if isinstance(v,(list,dict)) else v for k,v in row.items()})
    files[name]=out.getvalue()
def stats(values):
    good=[v for v in values if v is not None]
    return dict(n=len(good),missing=len(values)-len(good),min=min(good) if good else None,
                median=statistics.median(good) if good else None,mean=statistics.mean(good) if good else None,
                max=max(good) if good else None,sd_sample=statistics.stdev(good) if len(good)>1 else None)
def strictsum(values):
    values=list(values)
    return sum(values) if all(v is not None for v in values) else None
frozen=read('冻结-第一步-请求前.json'); candidate=read('候选批次.json'); original=read('汇总.json')
runlines=lines('逐条运行.jsonl'); calls=lines('冻结-第二步-调用后追加.jsonl')
complete=[(n,r) for n,r in runlines if r['kind']=='complete']; runs=[r for _,r in complete]
inputs={r['task_id']:r for r in frozen['inputs']}; groups=frozen['rules']['group_definitions']
expected={(t,g,seed) for t in inputs for g in groups for seed in frozen['seeds']}
actual={(r['task_id'],r['group'],r['seed']) for r in runs}
assert len(runs)==len(actual)==200 and actual==expected
assert len(expected)==frozen['rules']['planned_logical_runs'] and len(frozen['seeds'])==10
assert not [r for _,r in runlines if r['kind'] not in ('start','complete')]
assert all(r['attempt']==1 for r in runs)
assert len(candidate)==10 and len(calls)==22 and all(r['source']=='live' for _,r in calls)
assert len({(r['task_id'],r['attempt']) for _,r in calls})==22
normal=[r for r in runs if not r['fault_injected']]; fault=[r for r in runs if r['fault_injected']]
assert len(normal)==160 and all(r['formally_passed'] for r in normal)
assert len(fault)==40 and not any(r['formally_passed'] for r in fault)
assert not any(r['injected'] for r in runs if r['arm_id']=='A')
bykey={(r['task_id'],r['arm_id'],r['seed']):r for r in runs}
pairs=[]
for task_id in inputs:
 for seed in frozen['seeds']:
    a=bykey[task_id,'A',seed];b=bykey[task_id,'B',seed]
    both=a['formally_passed'] and b['formally_passed']; qa=a.get('quality');qb=b.get('quality')
    quality=lambda q:(q['interest_score'],q['planned_count'],-q['drive_seconds'])
    compare=('equal' if quality(qa)==quality(qb) else 'A' if quality(qa)>quality(qb) else 'B') if both and qa is not None and qb is not None else None
    pairs.append(dict(task_id=task_id,seed=seed,fault_injected=a['fault_injected'],both_passed=both,
                      one_side_passed=a['formally_passed']!=b['formally_passed'],both_failed=not a['formally_passed'] and not b['formally_passed'],
                      quality_better=compare,A_quality=qa,B_quality=qb))
assert Counter(p['quality_better'] for p in pairs if not p['fault_injected'])=={'equal':80}
csvout('配对质量.csv',pairs)
taskrows=[]; statrows=[]; timingrows=[]; airows=[]; attemptrows=[]; costrows=[]; rawrows=[]
for n,r in complete:
 rawrows.append(dict(task_id=r['task_id'],arm=r['arm_id'],seed=r['seed'],stratum=r['stratum'],fault_injected=r['fault_injected'],
                     status=r['status'],formally_passed=r['formally_passed'],injected=r['injected'],ai_degraded=r['ai_degraded'],
                     quality=r.get('quality'),search_ms=r['timing'].get('search_ms'),replay_ms=r['timing'].get('replay_ms'),
                     submissions=r['counts'].get('submissions'),calculations=r['counts'].get('calculations'),
                     final_verifications=r['counts'].get('final_verifications'),source_jsonl_line=n))
for task_id,inp in inputs.items():
 c=candidate[task_id]; first=c['attempts'][0]; taskcalls=[r for _,r in calls if r['task_id']==task_id]
 for group,g in groups.items():
    subset=[r for r in runs if r['task_id']==task_id and r['group']==group]
    taskrows.append(dict(task_id=task_id,title=inp['title'],stratum=inp['stratum'],fault_injected=inp['fault_injected'],
                         arm=g['arm_id'],group_label=g['label'],planned=len(frozen['seeds']),recorded=len(subset),
                         passed=sum(r['formally_passed'] for r in subset),failed=sum(not r['formally_passed'] for r in subset),
                         injected=sum(r['injected'] for r in subset),ai_degraded=sum(r['ai_degraded'] for r in subset),
                         injection_kinds=dict(Counter(r['injection_kind'] or 'none' for r in subset)),
                         failure_statuses=dict(Counter(r['status'] for r in subset if not r['formally_passed'])),
                         diagnostic_fully_calculable=[(r.get('best_diagnostic') or {}).get('fully_calculable') for r in subset if not r['formally_passed']]))
    row=dict(task_id=task_id,arm=g['arm_id'],stratum=inp['stratum'],planned=len(frozen['seeds']))
    for metric in ('search_ms','submissions','calculations','cache_hits','final_verifications'):
     vals=[r['timing'].get(metric) if metric=='search_ms' else r['counts'].get(metric) for r in subset]
     row.update({metric+'_'+k:v for k,v in stats(vals).items()})
    statrows.append(row)
 timingrows.append(dict(task_id=task_id,model_generation_ms=c.get('model_generation_ms'),candidate_calculation_ms=c.get('candidate_calculation_ms'),
                        first_end_to_end_ms=c.get('first_end_to_end_ms'),first_end_to_end_run=c.get('first_end_to_end_run'),
                        note='同进程首个GA完成间隔，包含等待其他任务候选；不是独立交互延迟',replay_ms=None))
 airows.append(dict(task_id=task_id,stratum=inp['stratum'],first_status=first['status'],
                    first_legal=first['status'] in ('passed','calc_failed'),
                    first_evaluation_fully_calculable=(first.get('evaluation') or {}).get('fully_calculable'),
                    first_formally_passed=first['status']=='passed',final_passed=c['ai_passed'],attempts=len(taskcalls),
                    feedback_rounds=c['feedback_rounds_used'],injection_kind=c['inject_kind'],ai_degraded=c['ai_degraded'],
                    derived_seed_present=c.get('derived_seed_route') is not None,
                    prompt_tokens=strictsum(r['usage'].get('prompt_tokens') for r in taskcalls),
                    completion_tokens=strictsum(r['usage'].get('completion_tokens') for r in taskcalls),
                    total_tokens=strictsum(r['usage'].get('total_tokens') for r in taskcalls),source_candidate_key=task_id))
price=frozen['request_policy']['public_request_config']['price_table']
for n,r in calls:
 c=candidate[r['task_id']]; a=next(a for a in c['attempts'] if a['attempt']==r['attempt']);u=r.get('usage') or {};cost=r['cost']
 numerator=((u['prompt_tokens']-u['cached_tokens'])*price['input_micros_per_million']+u['cached_tokens']*price['cached_input_micros_per_million']+u['completion_tokens']*price['output_micros_per_million'])
 calculated=(numerator+999999)//1000000
 assert calculated==cost['estimated_by_frozen_price_micros']
 assert cost['actual_verifiable_micros'] is None
 attemptrows.append(dict(task_id=r['task_id'],attempt=r['attempt'],is_feedback=r['attempt']>1,status=r['status'],source=r['source'],
                         failure_category=r['failure_category'] or None,order=a.get('order'),
                         evaluation_fully_calculable=(a.get('evaluation') or {}).get('fully_calculable'),
                         conflict_messages=(a.get('evaluation') or {}).get('conflict_messages'),schema_message=a.get('message'),
                         prompt_tokens=u.get('prompt_tokens'),cached_tokens=u.get('cached_tokens'),completion_tokens=u.get('completion_tokens'),total_tokens=u.get('total_tokens'),
                         source_step2_line=n))
 costrows.append(dict(task_id=r['task_id'],attempt=r['attempt'],local_reservation_micros=cost.get('local_reservation_micros'),
                      estimated_by_frozen_price_micros=cost.get('estimated_by_frozen_price_micros'),recomputed_estimate_micros=calculated,
                      supplier_actual_micros=cost.get('actual_verifiable_micros'),price_version=price['version'],source_date=price['source_date'],source_step2_line=n))
usage={k:strictsum(r['usage'].get(k) for _,r in calls) for k in ('prompt_tokens','cached_tokens','completion_tokens','total_tokens')}
assert usage=={'prompt_tokens':28764,'cached_tokens':0,'completion_tokens':1163,'total_tokens':29927}
estimate=strictsum(r['recomputed_estimate_micros'] for r in costrows);assert estimate==66832
first_pass=sum(r['first_formally_passed'] for r in airows);final_pass=sum(r['final_passed'] for r in airows)
first_full=sum(r['first_evaluation_fully_calculable'] is True for r in airows)
assert first_pass==3 and final_pass==5
assert original['ai_evaluation']['first_candidate_formally_passed']==first_pass
assert original['ai_evaluation']['final_passed_after_feedback']==final_pass
assert original['ai_evaluation']['usage_totals']['total_tokens']==usage['total_tokens']
verification=json.loads((DOC/'证据/T6-首批正式结果独立核验-20261102.json').read_text(encoding='utf-8-sig'))
assert verification['estimated_cost_micros']==estimate and verification['normal_passed']==len(normal)
summary=dict(batch_id=frozen['batch_id'],planned=len(expected),normal_planned=len(normal),fault_planned=len(fault),task_denominator=len(inputs),attempt_denominator=len(calls),
             normal_passed=sum(r['formally_passed'] for r in normal),fault_passed=sum(r['formally_passed'] for r in fault),fault_retained_failed=sum(not r['formally_passed'] for r in fault),completed_unique_keys=len(actual),
             normal_pair_quality=dict(A_better=sum(p['quality_better']=='A' for p in pairs if not p['fault_injected']),equal=sum(p['quality_better']=='equal' for p in pairs if not p['fault_injected']),B_better=sum(p['quality_better']=='B' for p in pairs if not p['fault_injected']),denominator=sum(p['both_passed'] for p in pairs if not p['fault_injected'])),
             initial_normal_passed=sum(r['formally_passed'] and r['stratum']=='initial_normal' for r in runs),remaining_normal_passed=sum(r['formally_passed'] and r['stratum']=='remaining_normal' for r in runs),
             ai=dict(first_legal=sum(r['first_legal'] for r in airows),first_passed=first_pass,final_passed=final_pass,
                     feedback_added_passed=final_pass-first_pass,first_evaluation_fully_calculable=first_full,
                     original_summary_first_candidate_calculable=original['ai_evaluation']['first_candidate_calculable'],
                     repaired_tasks=sum(r['derived_seed_present'] for r in airows)),
             source_counts=dict(Counter(r['source'] for _,r in calls)),usage=usage,estimated_cost_micros=estimate,
             estimated_cost_yuan=estimate/1000000,supplier_actual_charge=None,
             cumulative_reservations_micros=strictsum(r['local_reservation_micros'] for r in costrows),
             failure_categories=dict(Counter(r['failure_category'] for r in attemptrows if r['failure_category'])),
             normal_search_ms_by_arm={a:stats([r['timing'].get('search_ms') for r in normal if r['arm_id']==a]) for a in ('A','B')},
             timing_by_task=timingrows,task_groups=taskrows)
for name,rows in [('任务AB结果.csv',taskrows),('搜索描述统计.csv',statrows),('逐条运行后处理.csv',rawrows),
                  ('AI任务.csv',airows),('AI尝试.csv',attemptrows),('费用逐次.csv',costrows),('任务计时.csv',timingrows)]:csvout(name,rows)
csvout('费用口径.csv',[
 dict(metric='服务usage',value=usage['total_tokens'],unit='tokens',denominator=len(calls),note='prompt/completion详见机器汇总；候选复用不乘10'),
 dict(metric='预留周转上界合计',value=summary['cumulative_reservations_micros'],unit='微元',denominator=len(calls),note='不是支出，不是同时占用峰值'),
 dict(metric='冻结价表保守估算',value=estimate,unit='微元',denominator=len(calls),note='逐次向上取整后求和，0.066832元；非供应商实扣'),
 dict(metric='供应商可核实实扣',value=None,unit='微元',denominator=len(calls),note='未知保持null')])
files['机器汇总.json']=dump(summary)
files['数据核对.json']=dump(dict(checks_passed=True,unique_plan_keys=200,normal_passed=160,fault_failed=40,quality_equal=80,
                                usage=usage,cost_micros=estimate,source_files_written=False,GA_runs=0,network_calls=0,
                                calculable_label_difference=dict(original_summary=original['ai_evaluation']['first_candidate_calculable'],
                                                                first_evaluation_fully_calculable=first_full)))
source_names=['冻结-第一步-请求前.json','冻结-第二步-调用后追加.jsonl','候选批次.json','逐条运行.jsonl','汇总.json','正式实验报告.md']
files['来源索引.json']=dump(dict(batch_dir=str(BATCH),sources={name:str(BATCH/name) for name in source_names},
 independent_verification=str(DOC/'证据/T6-首批正式结果独立核验-20261102.json'),
 field_formulas=dict(success='count(formally_passed=true)，按冻结task/group/seed唯一键',
 quality='仅双通过，lexicographic max(interest_score,planned_count,-drive_seconds)',
 descriptives='每任务每组10种子；min/median/mean/max/样本标准差(n-1)，n及missing另列',
 cost='ceil(((prompt-cached)*input_price+cached*cached_price+completion*output_price)/1000000)，逐次相加',
 null='CSV用字面量null，JSON用null；不补0；只对明确计数的零事件写0',
 calculable='AI任务保留evaluation.fully_calculable原字段，原汇总同名指标按formally_passed计数，分列解释'),
 locators='AI尝试/费用逐次的source_step2_line和逐条运行后处理的source_jsonl_line为原文件1基行号'))
print(json.dumps(dict(files=files),ensure_ascii=False))




