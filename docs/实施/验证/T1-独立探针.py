"""Independent orchestration review probes; never writes the implementation tree."""
import sys
import json
from dataclasses import replace
sys.path.insert(0, r'D:\ai\deepseek\毕业设计')
from tripcalc import calculate, CurrentActivity, VisitRecord, Payment, Money, Interval
from tests import fixtures as F

base = F.initial_request(rests=())
remaining = F.remaining_request(current_sod=50000, current_location_id='SYN-B', visits=(VisitRecord('SYN-B', result='completed'),))
cases = []
def error_case(name, request):
    cases.append((name, request, lambda r: bool(r.errors)))
error_case('unhashable_order_id', replace(base, order=([],)))
error_case('unhashable_origin_id', replace(base, origin_id=[]))
error_case('unhashable_candidate_id', replace(base, candidate_ids=([],)))
error_case('unhashable_current_location', replace(remaining, execution=replace(remaining.execution, current_location_id=[])))
error_case('unhashable_visit_id', replace(remaining, execution=replace(remaining.execution, visits=(VisitRecord([]),))))
error_case('unhashable_payment_id', replace(remaining, execution=replace(remaining.execution, payments=(Payment([], Money.known(1)),))))
activity = F.remaining_request(current_sod=41400, current_location_id='SYN-A', current_activity=CurrentActivity('SYN-A',39600,46800))
error_case('activity_start_disagrees_with_fact', replace(activity, execution=replace(activity.execution, visits=(VisitRecord('SYN-A', arrive_sod=39000, visit_start_sod=39000),))))
error_case('active_activity_already_left', replace(activity, execution=replace(activity.execution, visits=(VisitRecord('SYN-A', arrive_sod=39000, visit_start_sod=39600, leave_sod=41000),))))
error_case('origin_is_not_a_completed_attraction', F.remaining_request(current_sod=50000, current_location_id='SYN-O0', visits=(VisitRecord('SYN-O0', result='completed'),)))
error_case('future_actual_visit_times', replace(remaining, execution=replace(remaining.execution, visits=(VisitRecord('SYN-B', arrive_sod=51000, visit_start_sod=52000, leave_sod=53000, result='completed'),))))
error_case('rest_done_out_of_day', replace(remaining, execution=replace(remaining.execution, rests_done=(Interval(-10,100),))))
error_case('rest_missed_out_of_day', replace(remaining, execution=replace(remaining.execution, rests_missed=(Interval(-10,100),))))
error_case('future_rest_falsely_marked_done', replace(remaining, rest_intervals=(Interval(51000,52000),), execution=replace(remaining.execution, rests_done=(Interval(51000,52000),))))
error_case('rest_both_done_and_missed', replace(remaining, rest_intervals=(Interval(43200,46800),), execution=replace(remaining.execution, rests_done=(Interval(43200,46800),), rests_missed=(Interval(43200,46800),))))
node = F.make_node('A', windows=((46800,61200),(32400,43200)))
nodes, legs = F.simple_world(node)
unsorted = F.initial_request(order=('A',), candidates=('A',), must_visit=(), interests=(), rests=(), nodes=nodes, legs=legs, depart_sod=31500, deadline_sod=39600)
cases.append(('unsorted_windows_still_choose_earliest', unsorted, lambda r: r.formally_passed and r.finish_sod == 36900))
after_closing = replace(activity, deadline_sod=75600, execution=replace(activity.execution, current_activity=CurrentActivity('SYN-A',39600,64800)))
cases.append(('current_future_visit_crosses_closing', after_closing, lambda r: not r.formally_passed and any(c.code == 'VISIT_WINDOW_IMPOSSIBLE' for c in r.conflicts)))

failures = 0
for name, request, expected in cases:
    try:
        result = calculate(request)
        passed = expected(result)
        output = dict(case=name, passed=passed, errors=[x.code for x in result.errors], conflicts=[x.code for x in result.conflicts], formally_passed=result.formally_passed, finish_sod=result.finish_sod)
    except Exception as exc:
        passed = False
        output = dict(case=name, passed=False, exception=type(exc).__name__, message=str(exc))
    failures += not passed
    print(json.dumps(output, ensure_ascii=False))
print(json.dumps(dict(total=len(cases), failures=failures)))
sys.exit(bool(failures))
