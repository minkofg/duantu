"""T1 独立验收修正的回归测试。

对应 docs/派发/T1-验收修正.md 的六类缺陷；每条都从公开入口复现过，
预期来自修正后的规则本身，不由核算器输出反推。
"""

from __future__ import annotations

import dataclasses
import unittest

from tests import fixtures as F
from tripcalc import (
    SEG_DRIVE,
    SEG_FIXED_ACTIVITY,
    SEG_REST,
    SEG_VISIT,
    SEG_WAIT,
    CurrentActivity,
    Duration,
    Interval,
    LegSnapshot,
    Money,
    Payment,
    VisitRecord,
    calculate,
)
from tripcalc import codes as C


def codes_of(result):
    return sorted(error.code for error in result.errors)


def conflict_codes(result):
    return sorted(conflict.code for conflict in result.conflicts)


def details_of(result, code):
    return sorted(str(error.detail) for error in result.errors if error.code == code)


def of_kind(result, kind):
    return [segment for segment in result.segments if segment.kind == kind]


def desc(segment):
    if segment.kind == SEG_DRIVE:
        return (segment.kind, segment.start_sod, segment.end_sod, f"{segment.from_node_id}->{segment.to_node_id}")
    return (segment.kind, segment.start_sod, segment.end_sod, segment.node_id)


def blank(result):
    return (
        not result.fully_calculable
        and not result.timeline_feasible
        and not result.future_hard_constraints_passed
        and not result.budget_passed
        and not result.formally_passed
        and result.segments == ()
        and result.finish_sod is None
    )


class InvalidIdTypeTests(unittest.TestCase):
    """缺陷 1：任何集合/字典查找之前先校验 ID 是非空字符串。"""

    def test_order_with_non_string_id(self):
        result = calculate(dataclasses.replace(F.initial_request(rests=()), order=([],)))
        self.assertIn(C.E_INVALID_ID, codes_of(result))
        self.assertIn("order[0]", details_of(result, C.E_INVALID_ID))
        self.assertTrue(blank(result))

    def test_origin_id_with_non_string_value(self):
        result = calculate(dataclasses.replace(F.initial_request(rests=()), origin_id=[]))
        self.assertIn(C.E_INVALID_ID, codes_of(result))
        self.assertIn("origin_id", details_of(result, C.E_INVALID_ID))

    def test_origin_id_with_dict_value(self):
        result = calculate(dataclasses.replace(F.initial_request(rests=()), origin_id={"a": 1}))
        self.assertIn(C.E_INVALID_ID, codes_of(result))

    def test_candidate_ids_with_non_string_id(self):
        result = calculate(dataclasses.replace(F.initial_request(rests=()), candidate_ids=([],)))
        self.assertIn(C.E_INVALID_ID, codes_of(result))
        self.assertIn("candidate_ids[0]", details_of(result, C.E_INVALID_ID))

    def test_must_visit_ids_with_non_string_id(self):
        result = calculate(dataclasses.replace(F.initial_request(rests=()), must_visit_ids=([],)))
        self.assertIn(C.E_INVALID_ID, codes_of(result))

    def test_reservation_ids_with_non_string_id(self):
        result = calculate(dataclasses.replace(F.initial_request(rests=()), confirmed_reservation_ids=([],)))
        self.assertIn(C.E_INVALID_ID, codes_of(result))

    def test_node_id_with_non_string_value(self):
        broken = dataclasses.replace(F.base_dataset().nodes[1], node_id=[])
        nodes = (F.base_dataset().nodes[0], broken) + F.base_dataset().nodes[2:]
        result = calculate(F.initial_request(nodes=nodes, rests=()))
        self.assertIn(C.E_INVALID_ID, codes_of(result))

    def test_leg_endpoints_with_non_string_ids(self):
        legs = F.base_dataset().legs + (LegSnapshot([], "SYN-A", 100),)
        result = calculate(F.initial_request(legs=legs, rests=()))
        self.assertIn(C.E_INVALID_ID, codes_of(result))
        self.assertTrue(any("from_node_id" in item for item in details_of(result, C.E_INVALID_ID)))

        legs2 = F.base_dataset().legs + (LegSnapshot("SYN-A", {}, 100),)
        result2 = calculate(F.initial_request(legs=legs2, rests=()))
        self.assertIn(C.E_INVALID_ID, codes_of(result2))

    def test_current_location_with_non_string_id(self):
        result = calculate(F.remaining_request(order=(), current_sod=32400, current_location_id=[]))
        self.assertIn(C.E_INVALID_ID, codes_of(result))
        self.assertIn("current_location_id", details_of(result, C.E_INVALID_ID))

    def test_visit_record_with_non_string_id(self):
        result = calculate(
            F.remaining_request(order=(), current_sod=32400, current_location_id="SYN-O0", visits=(VisitRecord([]),))
        )
        self.assertIn(C.E_INVALID_ID, codes_of(result))

    def test_payment_with_non_string_id(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=32400,
                current_location_id="SYN-O0",
                payments=(Payment([], Money.known(1)),),
            )
        )
        self.assertIn(C.E_INVALID_ID, codes_of(result))

    def test_current_activity_with_non_string_id(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=41400,
                current_location_id="SYN-O0",
                current_activity=CurrentActivity([], 39600, 46800),
            )
        )
        self.assertIn(C.E_INVALID_ID, codes_of(result))

    def test_non_request_input_still_raises_type_error(self):
        with self.assertRaises(TypeError):
            calculate([1, 2, 3])


class ExecutionContradictionTests(unittest.TestCase):
    """缺陷 2：执行事实与当前活动矛盾必须结构化拒绝。"""

    def test_two_different_actual_visit_starts(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=41400,
                current_location_id="SYN-A",
                visits=(VisitRecord("SYN-A", arrive_sod=39000, visit_start_sod=39000),),
                current_activity=CurrentActivity("SYN-A", 39600, 46800),
                must_visit=("SYN-A",),
            )
        )
        self.assertIn(C.E_CURRENT_ACTIVITY_START_MISMATCH, codes_of(result))
        self.assertTrue(blank(result))

    def test_arrival_later_than_actual_start(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=41400,
                current_location_id="SYN-A",
                visits=(VisitRecord("SYN-A", arrive_sod=40000),),
                current_activity=CurrentActivity("SYN-A", 39600, 46800),
            )
        )
        self.assertIn(C.E_CURRENT_ACTIVITY_START_MISMATCH, codes_of(result))

    def test_in_progress_activity_may_not_have_leave(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=41400,
                current_location_id="SYN-A",
                visits=(VisitRecord("SYN-A", arrive_sod=39600, visit_start_sod=39600, leave_sod=41000),),
                current_activity=CurrentActivity("SYN-A", 39600, 46800),
                must_visit=("SYN-A",),
            )
        )
        self.assertIn(C.E_CURRENT_ACTIVITY_HAS_LEAVE, codes_of(result))
        self.assertTrue(blank(result))

    def test_actual_times_after_current_time(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=50000,
                current_location_id="SYN-A",
                visits=(
                    VisitRecord(
                        "SYN-A",
                        arrive_sod=51000,
                        visit_start_sod=52000,
                        leave_sod=53000,
                        result="completed",
                    ),
                ),
                must_visit=("SYN-A",),
            )
        )
        self.assertIn(C.E_ACTUAL_TIME_AFTER_CURRENT, codes_of(result))
        self.assertTrue(blank(result))
        self.assertFalse(result.return_only_eligible)

    def test_consistent_record_and_activity_still_pass(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=41400,
                current_location_id="SYN-A",
                visits=(VisitRecord("SYN-A", arrive_sod=39600, visit_start_sod=39600),),
                current_activity=CurrentActivity("SYN-A", 39600, 46800),
                must_visit=("SYN-A",),
            )
        )
        self.assertEqual(result.errors, ())
        self.assertTrue(result.formally_passed)
        self.assertFalse(result.return_only_eligible)


class OriginIsNotAnAttractionTests(unittest.TestCase):
    """缺陷 3：起点不能冒充已完成景点，也不能有门票付款项。"""

    def test_origin_cannot_be_a_completed_visit(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=32400,
                current_location_id="SYN-O0",
                visits=(VisitRecord("SYN-O0", result="completed"),),
            )
        )
        self.assertIn(C.E_VISIT_NODE_NOT_ATTRACTION, codes_of(result))
        self.assertFalse(result.formally_passed)
        self.assertFalse(result.return_only_eligible)
        self.assertTrue(blank(result))

    def test_origin_cannot_be_the_current_activity(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=41400,
                current_location_id="SYN-O0",
                current_activity=CurrentActivity("SYN-O0", 39600, 46800),
            )
        )
        self.assertIn(C.E_CURRENT_ACTIVITY_NOT_ATTRACTION, codes_of(result))

    def test_origin_cannot_have_a_ticket_payment(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=32400,
                current_location_id="SYN-O0",
                payments=(Payment("SYN-O0", Money.known(100)),),
            )
        )
        self.assertIn(C.E_PAYMENT_NODE_NOT_ATTRACTION, codes_of(result))
        self.assertTrue(blank(result))

    def test_confirmed_early_completion_of_a_real_attraction_still_counts(self):
        """Q14 规则保留：真实景点提前确认完成仍满足必去。"""

        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=43200,
                current_location_id="SYN-A",
                visits=(
                    VisitRecord(
                        "SYN-A",
                        arrive_sod=39600,
                        visit_start_sod=39600,
                        leave_sod=43200,
                        result="completed",
                    ),
                ),
                must_visit=("SYN-A",),
            )
        )
        self.assertEqual(result.errors, ())
        self.assertEqual(result.must_visit_satisfied_ids, ("SYN-A",))
        self.assertTrue(result.return_only_eligible)
        self.assertTrue(result.formally_passed)


class RestFactConsistencyTests(unittest.TestCase):
    """缺陷 4：完成/错过休息事实必须是合法的、已经结束的、互不矛盾的事实。"""

    def test_done_interval_out_of_day_range(self):
        result = calculate(
            F.remaining_request(
                order=(), current_sod=32400, current_location_id="SYN-O0", rests_done=(Interval(-10, 100),)
            )
        )
        self.assertIn(C.E_SOD_OUT_OF_RANGE, codes_of(result))

    def test_missed_interval_out_of_day_range(self):
        result = calculate(
            F.remaining_request(
                order=(), current_sod=32400, current_location_id="SYN-O0", rests_missed=(Interval(-10, 100),)
            )
        )
        self.assertIn(C.E_SOD_OUT_OF_RANGE, codes_of(result))

    def test_future_rest_cannot_be_marked_done(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=50000,
                current_location_id="SYN-O0",
                rests_done=(Interval(51000, 52000),),
                rests=(Interval(51000, 52000),),
            )
        )
        self.assertIn(C.E_REST_FACT_AFTER_CURRENT, codes_of(result))
        self.assertFalse(result.formally_passed)

    def test_future_rest_cannot_be_marked_missed(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=32400,
                current_location_id="SYN-O0",
                rests_missed=(Interval(43200, 46800),),
            )
        )
        self.assertIn(C.E_REST_FACT_AFTER_CURRENT, codes_of(result))

    def test_same_interval_cannot_be_both_done_and_missed(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=50400,
                current_location_id="SYN-O0",
                rests_done=(Interval(43200, 46800),),
                rests_missed=(Interval(43200, 46800),),
            )
        )
        self.assertIn(C.E_REST_DONE_AND_MISSED, codes_of(result))

    def test_partially_overlapping_done_and_missed(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=50400,
                current_location_id="SYN-O0",
                rests_done=(Interval(43200, 46800),),
                rests_missed=(Interval(45000, 48000),),
            )
        )
        self.assertIn(C.E_REST_DONE_AND_MISSED, codes_of(result))

    def test_missed_intervals_may_not_overlap_each_other(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=50400,
                current_location_id="SYN-O0",
                rests_missed=(Interval(43200, 46800), Interval(45000, 48000)),
            )
        )
        self.assertIn(C.E_REST_MISSED_OVERLAP, codes_of(result))

    def test_duplicate_done_interval_is_rejected(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=50400,
                current_location_id="SYN-O0",
                rests_done=(Interval(43200, 46800), Interval(43200, 46800)),
            )
        )
        self.assertIn(C.E_REST_DONE_OVERLAP, codes_of(result))

    def test_legitimate_past_facts_are_accepted(self):
        result = calculate(
            F.remaining_request(
                order=("SYN-A",),
                current_sod=50400,
                current_location_id="SYN-O0",
                candidates=("SYN-A",),
                must_visit=("SYN-A",),
                rests=(Interval(43200, 46800),),
                rests_done=(Interval(43200, 46800),),
                rests_missed=(Interval(32400, 36000),),
            )
        )
        self.assertEqual(result.errors, ())
        self.assertTrue(result.formally_passed)
        self.assertEqual(of_kind(result, SEG_REST), [])
        deviation_codes = sorted(deviation.code for deviation in result.deviations)
        self.assertIn(C.D_REST_ALREADY_DONE, deviation_codes)
        self.assertIn(C.D_REST_MISSED, deviation_codes)


class UnsortedOpenWindowTests(unittest.TestCase):
    """缺陷 5：开放窗口的输入次序不得改变最早解。"""

    def _world(self, windows):
        attraction = F.make_node(
            "SYN-A",
            windows=windows,
            duration=Duration.known(3600),
            ticket=Money.free(),
        )
        return F.simple_world(attraction, leg_in=900, leg_out=900)

    def _request(self, windows):
        nodes, legs = self._world(windows)
        return F.initial_request(
            order=("SYN-A",),
            candidates=("SYN-A",),
            must_visit=(),
            rests=(),
            depart_sod=31500,
            deadline_sod=39600,
            budget_cents=0,
            nodes=nodes,
            legs=legs,
        )

    def test_late_first_window_does_not_hide_the_earlier_solution(self):
        result = calculate(self._request(((46800, 61200), (32400, 43200))))
        expected = [
            (SEG_DRIVE, 31500, 32400, "SYN-O0->SYN-A"),
            (SEG_VISIT, 32400, 36000, "SYN-A"),
            (SEG_DRIVE, 36000, 36900, "SYN-A->SYN-O0"),
        ]
        self.assertEqual([desc(s) for s in result.segments], expected)
        self.assertEqual(result.finish_sod, 36900)
        self.assertTrue(result.future_hard_constraints_passed)
        self.assertTrue(result.formally_passed)

    def test_window_order_does_not_change_the_result(self):
        forward = calculate(self._request(((32400, 43200), (46800, 61200))))
        backward = calculate(self._request(((46800, 61200), (32400, 43200))))
        self.assertEqual([desc(s) for s in forward.segments], [desc(s) for s in backward.segments])
        self.assertEqual(forward.finish_sod, backward.finish_sod)

    def test_multi_window_with_fixed_rest_keeps_earliest_completion(self):
        nodes, legs = self._world(((46800, 61200), (32400, 43200)))
        result = calculate(
            F.initial_request(
                order=("SYN-A",),
                candidates=("SYN-A",),
                must_visit=(),
                rests=(Interval(43200, 46800, "午休"),),
                depart_sod=31500,
                deadline_sod=64800,
                budget_cents=0,
                nodes=nodes,
                legs=legs,
            )
        )
        expected = [
            (SEG_DRIVE, 31500, 32400, "SYN-O0->SYN-A"),
            (SEG_VISIT, 32400, 36000, "SYN-A"),
            (SEG_DRIVE, 36000, 36900, "SYN-A->SYN-O0"),
            (SEG_WAIT, 36900, 43200, "SYN-O0"),
            (SEG_REST, 43200, 46800, "SYN-O0"),
        ]
        self.assertEqual([desc(s) for s in result.segments], expected)
        self.assertEqual(result.finish_sod, 46800)
        self.assertEqual(result.total_wait_seconds, 6300)
        self.assertEqual(len(of_kind(result, SEG_VISIT)), 1)
        self.assertTrue(result.formally_passed)


class CurrentActivityWindowBoundaryTests(unittest.TestCase):
    """缺陷 6：当前固定游览尚未发生的部分必须落在开放窗口内。"""

    def _request(self, estimated_leave_sod, visit_start_sod=39600, current_sod=41400):
        return F.remaining_request(
            order=(),
            current_sod=current_sod,
            current_location_id="SYN-A",
            visits=(VisitRecord("SYN-A", arrive_sod=visit_start_sod, visit_start_sod=visit_start_sod),),
            current_activity=CurrentActivity("SYN-A", visit_start_sod, estimated_leave_sod),
            must_visit=("SYN-A",),
            deadline_sod=75600,
        )

    def test_estimated_leave_beyond_closing_is_a_conflict(self):
        result = calculate(self._request(64800))
        self.assertIn(C.C_VISIT_WINDOW_IMPOSSIBLE, conflict_codes(result))
        self.assertFalse(result.timeline_feasible)
        self.assertFalse(result.formally_passed)

    def test_estimated_leave_within_closing_is_legal(self):
        result = calculate(self._request(46800))
        self.assertEqual(result.conflicts, ())
        self.assertTrue(result.timeline_feasible)
        self.assertTrue(result.formally_passed)
        fixed = of_kind(result, SEG_FIXED_ACTIVITY)[0]
        self.assertEqual((fixed.start_sod, fixed.end_sod), (39600, 46800))
        self.assertTrue(fixed.is_prediction)

    def test_already_elapsed_deviation_is_kept_as_history(self):
        """实际开始早于当天开放（07:30 vs 08:30）属已发生的偏差，未来那段在窗口内即可。"""

        result = calculate(self._request(46800, visit_start_sod=27000, current_sod=41400))
        self.assertEqual(result.conflicts, ())
        self.assertNotIn(C.C_VISIT_WINDOW_IMPOSSIBLE, conflict_codes(result))
        self.assertTrue(result.formally_passed)

    def test_estimated_leave_equal_to_closing_is_legal(self):
        result = calculate(self._request(63000))
        self.assertEqual(result.conflicts, ())
        self.assertTrue(result.timeline_feasible)
        self.assertEqual(result.finish_sod, 63960)


class TimelineSummaryTests(unittest.TestCase):
    """尾项：时间轴不可行时，公开的时间汇总必须是未知值而不是 baseline 的部分汇总。"""

    def _summary(self, result):
        return (
            result.total_drive_seconds,
            result.total_wait_seconds,
            result.total_visit_seconds,
            result.total_rest_seconds,
        )

    def test_rest_without_legal_node_returns_unknown_summary(self):
        nodes, legs = F.simple_world(
            F.make_node("A", rest_allowed=False, ticket=Money.known(3000)),
            origin_rest_allowed=False,
        )
        result = calculate(
            F.initial_request(
                order=("A",),
                candidates=("A",),
                must_visit=(),
                rests=(Interval(43200, 46800, "午休"),),
                depart_sod=35100,
                deadline_sod=64800,
                budget_cents=5000,
                nodes=nodes,
                legs=legs,
            )
        )
        self.assertIn(C.C_REST_PLACEMENT_IMPOSSIBLE, conflict_codes(result))
        self.assertFalse(result.timeline_feasible)
        self.assertEqual(self._summary(result), (None, None, None, None))
        self.assertIsNone(result.finish_sod)
        self.assertIsNone(result.return_sod)
        # segments 保留为诊断，不被清空
        self.assertTrue(result.segments)
        # 金额核算独立：时间失败不清除已知的累计费用
        self.assertEqual(result.cumulative_ticket_cents, 3000)
        self.assertTrue(result.budget_passed)
        self.assertFalse(result.formally_passed)

    def test_window_too_short_for_full_visit_returns_unknown_summary(self):
        nodes, legs = F.simple_world(
            F.make_node(
                "A",
                windows=((28800, 30600),),
                duration=Duration.known(3600),
                ticket=Money.free(),
            )
        )
        result = calculate(
            F.initial_request(
                order=("A",),
                candidates=("A",),
                must_visit=(),
                rests=(),
                depart_sod=28800,
                deadline_sod=64800,
                budget_cents=0,
                nodes=nodes,
                legs=legs,
            )
        )
        self.assertIn(C.C_VISIT_WINDOW_IMPOSSIBLE, conflict_codes(result))
        self.assertFalse(result.timeline_feasible)
        self.assertEqual(self._summary(result), (None, None, None, None))
        self.assertIsNone(result.finish_sod)
        self.assertIsNone(result.return_sod)

    def test_missing_directed_transport_returns_unknown_summary(self):
        dataset = F.dataset_with_fixture("FIX-MISSING-REVERSE-TRANSPORT")
        result = calculate(
            F.initial_request(
                order=("SYN-C", "SYN-A"),
                candidates=("SYN-C", "SYN-A"),
                must_visit=(),
                rests=(),
                budget_cents=8000,
                nodes=dataset.nodes,
                legs=dataset.legs,
            )
        )
        self.assertIn(C.C_MISSING_TRANSPORT, conflict_codes(result))
        self.assertFalse(result.timeline_feasible)
        self.assertEqual(self._summary(result), (None, None, None, None))
        self.assertEqual(result.cumulative_ticket_cents, 7500)

    def test_feasible_timeline_keeps_exact_summary(self):
        result = calculate(F.initial_request())
        self.assertTrue(result.timeline_feasible)
        self.assertEqual(self._summary(result), (2640, 0, 12600, 3600))
        self.assertEqual(result.finish_sod, 53940)
        self.assertEqual(result.return_sod, 53940)

    def test_deadline_conflict_keeps_summary_because_timeline_is_constructible(self):
        result = calculate(F.initial_request(deadline_sod=53939))
        self.assertTrue(result.timeline_feasible)
        self.assertFalse(result.future_hard_constraints_passed)
        self.assertEqual(result.deadline_overrun_seconds, 1)
        self.assertEqual(self._summary(result), (2640, 0, 12600, 3600))
        self.assertEqual(result.finish_sod, 53940)


if __name__ == "__main__":
    unittest.main()
