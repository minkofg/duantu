"""编排独立小案例：预期由手算与简单集合枚举给出，不用生产核算器生成预期。"""
import sys, json, itertools, random, unittest
from dataclasses import replace
from pathlib import Path
sys.path.insert(0, r'D:\ai\deepseek\毕业设计')
from tripcalc import (NodeSnapshot, LegSnapshot, Money, Duration, Interval, ValueStatus,
                      ExecutionSnapshot, VisitRecord, CurrentActivity, Payment)
from routesearch import SearchInput, SearchParams, run_search

def node(code, cost=0, duration=3600, tags=(), windows=((28800,64800),), rest=True):
    return NodeSnapshot(code,code,'origin' if code=='O' else 'attraction',True,tuple(tags),
        Money.not_applicable() if code=='O' else Money.known(cost),
        Duration.not_applicable() if code=='O' else Duration.known(duration),
        tuple(Interval(*w) for w in windows),ValueStatus.KNOWN,False,rest)

def inp(nodes, **changes):
    ids=tuple(n.node_id for n in nodes)
    base=dict(mode='initial',date='2026-10-25',origin_id='O',depart_sod=28800,
      deadline_sod=64800,budget_cents=10000,interest_tags=('x','y'),reservation_ids=(),
      rest_intervals=(),nodes=tuple(nodes),legs=tuple(LegSnapshot(a,b,600) for a in ids for b in ids if a!=b),
      searchable_ids=tuple(x for x in ids if x!='O'))
    base.update(changes)
    return SearchInput(**base)

PARAMS=SearchParams(population=40,max_generations=30,max_submissions=1000,wall_clock_limit_seconds=20)

class IndependentCore(unittest.TestCase):
    def test_subset_objective_and_mandatory_with_independent_enumeration(self):
        data={'A':(2000,1),'B':(3000,1),'C':(4000,2)}
        feasible=[]
        for size in range(1,4):
            for order in itertools.permutations(data,size):
                cost=sum(data[c][0] for c in order)
                if cost<=6000 and 'A' in order:
                    feasible.append(((-sum(data[c][1] for c in order),-size,(size+1)*600),order))
        target=min(k for k,_ in feasible)
        self.assertEqual(target,(-3,-2,1800)) # A+C:6000分,3兴趣,2景点
        request=inp([node('O'),node('A',2000,tags=('x',)),node('B',3000,tags=('x',)),node('C',4000,tags=('x','y'))],budget_cents=6000,must_visit_ids=('A',))
        for seed in (0,7,29):
            result=run_search(request,PARAMS,seed=seed)
            self.assertTrue(result.succeeded,result.as_dict())
            self.assertEqual(set(result.best.route),{'A','C'})
            e=result.final_verification
            self.assertEqual((-e.interest_score,-e.planned_count,e.drive_seconds),target)

    def test_rest_and_windows_hand_calculated(self):
        request=inp([node('O'),node('A',duration=7200,windows=((36000,43200),)),node('B',duration=3600,windows=((46800,54000),))],depart_sod=32400,must_visit_ids=('A','B'),rest_intervals=(Interval(43200,46800),))
        result=run_search(request,PARAMS,seed=7)
        self.assertTrue(result.succeeded,result.as_dict())
        self.assertEqual(result.best.route,('A','B'))
        calc=result.final_verification.result
        self.assertEqual(calc.return_sod,51600) # A10-12,休12-13,B13:10-14:10,原点14:20
        self.assertEqual(calc.total_drive_seconds,1800)
        self.assertEqual(calc.total_rest_seconds,3600)

    def test_remaining_current_activity_and_paid_history(self):
        execution=ExecutionSnapshot(37800,'C',visits=(VisitRecord('A',28800,28800,32400,'completed'),VisitRecord('C',36000,36000)),payments=(Payment('A',Money.known(1000)),Payment('C',Money.known(1000))),current_activity=CurrentActivity('C',36000,39600))
        request=inp([node('O'),node('A',1000),node('B',2000,duration=1800,tags=('x',)),node('C',1000)],mode='remaining',depart_sod=0,budget_cents=4000,searchable_ids=('B',),must_visit_ids=('B',),execution=execution)
        result=run_search(request,PARAMS,seed=7)
        self.assertTrue(result.succeeded,result.as_dict())
        self.assertEqual(result.best.route,('B',))
        calc=result.final_verification.result
        self.assertEqual(calc.return_sod,42600) # C11点离开,B11:10-11:40,11:50返回
        self.assertEqual(calc.cumulative_ticket_cents,4000)
        self.assertEqual(execution.current_activity.estimated_leave_sod,39600)
        self.assertIsNone(execution.visits[1].leave_sod)

    def test_return_only_budget_and_initial_empty(self):
        execution=ExecutionSnapshot(43200,'A',visits=(VisitRecord('A',result='completed'),),payments=(Payment('A',Money.known(12000)),))
        request=inp([node('O'),node('A')],mode='remaining',depart_sod=0,searchable_ids=(),execution=execution,budget_cents=10000)
        failed=run_search(request,PARAMS,seed=7)
        self.assertFalse(failed.succeeded)
        passed=run_search(replace(request,budget_cents=12000,snapshot_key=''),PARAMS,seed=7)
        self.assertTrue(passed.succeeded,passed.as_dict())
        self.assertTrue(passed.final_verification.result.return_only)
        self.assertEqual(passed.final_verification.result.return_sod,43800)
        empty=run_search(inp([node('O')],searchable_ids=()),PARAMS,seed=7)
        self.assertFalse(empty.succeeded)

    def test_a14_cache_budget_and_small_budget(self):
        request=inp([node('O'),node('A')],must_visit_ids=('A',))
        params=replace(PARAMS,population=80,max_generations=100,max_submissions=4000)
        result=run_search(request,params,seed=11)
        self.assertEqual(result.counts['submissions'],4000)
        self.assertEqual(result.stop_reason,'budget_exhausted')
        self.assertEqual(result.counts['calculations'],1)
        self.assertEqual(result.counts['cache_hits'],3999)
        self.assertEqual(result.counts['final_verifications'],1)
        tiny=run_search(request,replace(params,max_submissions=1),seed=11)
        self.assertEqual(tiny.counts['submissions'],1)
        self.assertTrue(tiny.succeeded)

    def test_reproducible_without_global_random_mutation(self):
        request=inp([node('O'),node('A'),node('B')])
        before=random.getstate()
        first=run_search(request,PARAMS,seed=123)
        self.assertEqual(before,random.getstate())
        second=run_search(request,PARAMS,seed=123)
        for key in ('best','best_evaluation','counts','generations','stop_reason'):
            self.assertEqual(first.as_dict()[key],second.as_dict()[key],key)

    def test_snapshot_json_roundtrip_retains_known_money_and_time(self):
        from routesearch.serialize import input_to_dict,input_from_dict
        request=inp([node('O'),node('A',2000,tags=('x',))],must_visit_ids=('A',))
        restored=input_from_dict(json.loads(json.dumps(input_to_dict(request))))
        self.assertEqual(restored,request,'序列化不能把known金额/时长变成unknown')
        before=run_search(request,PARAMS,seed=7)
        after=run_search(restored,PARAMS,seed=7)
        self.assertEqual(before.as_dict()['best_evaluation'],after.as_dict()['best_evaluation'])

    def test_wall_clock_precedes_unspent_small_budget(self):
        from routesearch import Engine
        times=iter([0,0,1])
        request=inp([node('O'),node('A')],must_visit_ids=('A',))
        result=Engine(request,replace(PARAMS,population=40,max_submissions=5,wall_clock_limit_seconds=.5),seed=7,clock=lambda:next(times,1)).run()
        self.assertLess(result.counts['submissions'],5)
        self.assertEqual(result.stop_reason,'wall_clock_exhausted')

if __name__=='__main__': unittest.main(verbosity=2)
