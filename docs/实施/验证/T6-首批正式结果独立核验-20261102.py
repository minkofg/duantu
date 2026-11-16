"""只读重放冻结输入和已保存结果；不运行GA、不调用模型、不写主库或批次。"""
import json
import sqlite3
from collections import Counter
from pathlib import Path
import sys

sys.path.insert(0, 'D:/ai/deepseek/毕业设计')
from experiments import formal
from routesearch import RouteEvaluator
from aiadapter.config import PriceTable

batch = Path('D:/ai/deepseek/毕业设计/docs/实施/证据/T6-真实资料正式实验/realdata-formal-20261102T203912-069b98')
comparison = formal.verify_formal_snapshot(batch)
step1 = formal.read_step1(batch)
bindings = formal.bindings_from_freeze(step1)
records = formal.read_records(batch / formal.RUNS_NAME)
complete = [r for r in records if r['kind'] == 'complete']
expected = {formal.runner_module.run_key(t, g, s) for t, g, s in formal.plan_runs_from_step1(step1)}
assert len(complete) == len({r['run_key'] for r in complete}) == 200
assert {r['run_key'] for r in complete} == expected
assert Counter(r['kind'] for r in records) == {'start': 200, 'complete': 200}
normal = [r for r in complete if not r['fault_injected']]
fault = [r for r in complete if r['fault_injected']]
assert len(normal) == 160 and len(fault) == 40
assert all(r['formally_passed'] for r in normal)
assert all(not r['formally_passed'] for r in fault)
replay = []
for r in complete:
    order = r['best_order'] if r['formally_passed'] else r['best_diagnostic']['order']
    value = RouteEvaluator(bindings[r['task_id']].search_input).evaluate(tuple(order))
    assert value.formally_passed == r['formally_passed'], r['run_key']
    if r['formally_passed']:
        assert formal.runner_module._calc_payload(value.result) == r['calculation'], r['run_key']
        assert {'interest_score': value.interest_score, 'planned_count': value.planned_count,
                'drive_seconds': value.drive_seconds} == r['quality'], r['run_key']
    else:
        assert value.summary() == r['best_diagnostic'], r['run_key']
    replay.append({'task': r['task_id'], 'group': r['group'], 'passed': value.formally_passed})
assert all(not r['injected'] for r in complete if r['arm_id'] == 'A')
pairs = {(r['task_id'], r['seed']): {} for r in complete}
for r in complete:
    pairs[r['task_id'], r['seed']][r['arm_id']] = r
assert all(set(p) == {'A', 'B'} for p in pairs.values())
equal = sum(p['A']['quality'] == p['B']['quality'] for p in pairs.values() if p['A']['formally_passed'] and p['B']['formally_passed'])
assert equal == 80
calls = formal.read_step2(batch)
assert len(calls) == 22 and all(r['source'] == 'live' for r in calls)
assert len({r['task_id'] for r in calls}) == 10
table = PriceTable(**step1['request_policy']['public_request_config']['price_table'])
estimated = sum(table.estimate_micros(prompt_tokens=r['usage']['prompt_tokens'],
    cached_tokens=r['usage']['cached_tokens'], completion_tokens=r['usage']['completion_tokens']) for r in calls)
assert estimated == 66832
with sqlite3.connect(Path('D:/ai/deepseek/毕业设计/db.sqlite3').as_uri()+'?mode=ro', uri=True) as c:
    row = c.execute('SELECT budget_micros,spent_micros,reserved_micros FROM planning_aibudget WHERE id=1').fetchone()
    ledger_count = c.execute('SELECT COUNT(*) FROM planning_ailedger').fetchone()[0]
assert row == (10000000, 127722, 0) and ledger_count == 26
summary = json.loads((batch / formal.SUMMARY_NAME).read_text(encoding='utf8'))
assert summary['model']['cost']['estimated_by_frozen_price_micros'] == estimated
assert summary['model']['cost']['actual_verifiable_micros'] is None
print(json.dumps({'batch_id': batch.name, 'source_comparison': comparison,
    'logical_run_keys_exact': True, 'normal_passed': 160, 'fault_retained_failed': 40,
    'independent_calculation_replays': len(replay), 'both_passed_quality_equal_pairs': equal,
    'a_group_never_injected': True, 'live_attempts': len(calls),
    'usage': {k: sum(r['usage'][k] for r in calls) for k in ('prompt_tokens','completion_tokens','total_tokens')},
    'estimated_cost_micros': estimated, 'supplier_actual_charge': None,
    'budget_remaining_micros': row[0]-row[1]-row[2], 'budget_reserved_micros': row[2],
    'ledger_rows': ledger_count, 'ga_runs_in_verifier': 0, 'model_calls_in_verifier': 0}, ensure_ascii=False, indent=2))
