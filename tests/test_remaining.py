"""剩余模式（执行中重规划）测试。

预期值来自 T0 手算（HC-3 / HC-4）与 D06/D07、Q14、P09 的规则，不由核算器输出反推。
"""

from __future__ import annotations

import unittest

from tests import fixtures as F
from tripcalc import (
    SEG_DRIVE,
    SEG_FIXED_ACTIVITY,
    SEG_REST,
    SEG_VISIT,
    CurrentActivity,
    HistoryDeviation,
    Money,
    Payment,
    VisitRecord,
    calculate,
)
from tripcalc import codes as C


def of_kind(result, kind):
    return [segment for segment in result.segments if segment.kind == kind]


def codes_of(result):
    return sorted(conflict.code for conflict in result.conflicts)


def deviation_codes(result):
    return sorted(deviation.code for deviation in result.deviations)


class PaidOverBudgetReturnOnlyTests(unittest.TestCase):
    """HC-4 / A03：预算 100 元、实际已付 120 元、仅返程。"""

    def _request(self, budget_cents=10000):
        return F.remaining_request(
            order=(),
            current_sod=57600,
            current_location_id="SYN-E",
            visits=(
                VisitRecord("SYN-C", result="completed"),
                VisitRecord("SYN-D", result="completed"),
                VisitRecord("SYN-E", result="completed"),
            ),
            payments=(
                Payment("SYN-C", Money.known(4500)),
                Payment("SYN-E", Money.known(5000)),
                Payment("SYN-D", Money.known(2500)),
            ),
            must_visit=("SYN-C",),
            budget_cents=budget_cents,
            history_deviations=(
                HistoryDeviation(
                    kind="overspend",
                    detail="预算 10000 分条件下实际已付 12000 分，已超支 2000 分",
                    amount_cents=2000,
                ),
            ),
        )

    def test_return_only_timeline_and_budget(self):
        result = calculate(self._request())
        self.assertEqual(
            [(s.kind, s.start_sod, s.end_sod, s.from_node_id, s.to_node_id) for s in result.segments],
            [(SEG_DRIVE, 57600, 59580, "SYN-E", "SYN-O0")],
        )
        self.assertEqual(result.return_sod, 59580)
        self.assertEqual(result.finish_sod, 59580)
        self.assertEqual(result.paid_total_cents, 12000)
        self.assertEqual(result.future_due_total_cents, 0)
        self.assertEqual(result.cumulative_ticket_cents, 12000)
        self.assertEqual(result.budget_overrun_cents, 2000)
        self.assertFalse(result.budget_passed)
        self.assertIn(C.C_BUDGET_EXCEEDED, codes_of(result))

    def test_flags_and_return_only_eligibility(self):
        result = calculate(self._request())
        self.assertTrue(result.fully_calculable)
        self.assertTrue(result.timeline_feasible)
        self.assertTrue(result.future_hard_constraints_passed)
        self.assertFalse(result.formally_passed)
        self.assertTrue(result.return_only)
        self.assertFalse(result.return_only_eligible)
        self.assertIn(C.D_RETURN_ONLY_NOT_ELIGIBLE, deviation_codes(result))

    def test_history_deviation_is_preserved(self):
        result = calculate(self._request())
        history = [d for d in result.deviations if d.code == C.D_HISTORY]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].amount_cents, 2000)

    def test_raising_budget_passes_but_does_not_erase_history(self):
        result = calculate(self._request(budget_cents=13000))
        self.assertTrue(result.budget_passed)
        self.assertIsNone(result.budget_overrun_cents)
        self.assertTrue(result.formally_passed)
        self.assertTrue(result.return_only_eligible)
        history = [d for d in result.deviations if d.code == C.D_HISTORY]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].amount_cents, 2000)
        self.assertEqual(result.paid_total_cents, 12000)


class CurrentActivityTests(unittest.TestCase):
    """P09：仍在游览的当前活动固定保留，预计离开只作预测。"""

    def _request(self, estimated_leave_sod, current_sod=41400):
        return F.remaining_request(
            order=(),
            current_sod=current_sod,
            current_location_id="SYN-A",
            visits=(VisitRecord("SYN-A", arrive_sod=39600, visit_start_sod=39600),),
            current_activity=CurrentActivity("SYN-A", 39600, estimated_leave_sod),
            must_visit=("SYN-A",),
            budget_cents=5000,
        )

    def test_prediction_is_not_a_completed_visit_and_timeline_starts_at_estimate(self):
        result = calculate(self._request(46800))
        fixed = of_kind(result, SEG_FIXED_ACTIVITY)
        self.assertEqual(len(fixed), 1)
        self.assertEqual((fixed[0].start_sod, fixed[0].end_sod), (39600, 46800))
        self.assertTrue(fixed[0].is_prediction)
        self.assertEqual(of_kind(result, SEG_VISIT), [])
        self.assertEqual(result.timeline_start_sod, 39600)
        self.assertEqual(result.finish_sod, 47760)
        self.assertEqual(result.total_visit_seconds, 0)
        self.assertEqual(result.total_drive_seconds, 960)

    def test_no_extra_standard_visit_after_estimate(self):
        result = calculate(self._request(46800))
        drives = of_kind(result, SEG_DRIVE)
        self.assertEqual(len(drives), 1)
        self.assertEqual(drives[0].start_sod, 46800)

    def test_flags_and_deviations(self):
        result = calculate(self._request(46800))
        self.assertTrue(result.timeline_feasible)
        self.assertTrue(result.future_hard_constraints_passed)
        self.assertEqual(result.must_visit_satisfied_ids, ("SYN-A",))
        self.assertEqual(result.must_visit_unmet_ids, ())
        self.assertTrue(result.return_only)
        self.assertFalse(result.return_only_eligible)
        self.assertIn(C.D_CURRENT_ACTIVITY_UNCONFIRMED, deviation_codes(result))
        self.assertIn(C.D_RETURN_ONLY_NOT_ELIGIBLE, deviation_codes(result))
        self.assertEqual(result.future_due_total_cents, 3000)

    def test_estimate_too_early_is_a_conflict_without_silently_delaying(self):
        result = calculate(self._request(43200))
        self.assertIn(C.C_CURRENT_ACTIVITY_LEAVE_TOO_EARLY, codes_of(result))
        self.assertTrue(result.timeline_feasible)
        self.assertFalse(result.future_hard_constraints_passed)
        self.assertFalse(result.formally_passed)
        fixed = of_kind(result, SEG_FIXED_ACTIVITY)[0]
        self.assertEqual((fixed.start_sod, fixed.end_sod), (39600, 43200))


class VisitResultTests(unittest.TestCase):
    """Q14：实际是否完成由用户确认，不按实际时长推断。"""

    def _request(self, result_value):
        return F.remaining_request(
            order=(),
            current_sod=43200,
            current_location_id="SYN-A",
            visits=(
                VisitRecord(
                    "SYN-A",
                    arrive_sod=39600,
                    visit_start_sod=39600,
                    leave_sod=43200,
                    result=result_value,
                ),
            ),
            must_visit=("SYN-A",),
            budget_cents=5000,
        )

    def test_confirmed_completion_satisfies_must_visit_despite_short_stay(self):
        result = calculate(self._request("completed"))
        self.assertEqual(result.must_visit_satisfied_ids, ("SYN-A",))
        self.assertEqual(result.must_visit_unmet_ids, ())
        self.assertTrue(result.return_only_eligible)
        self.assertTrue(result.formally_passed)
        self.assertEqual(result.finish_sod, 44160)

    def test_left_early_does_not_satisfy_must_visit(self):
        result = calculate(self._request("left_early"))
        self.assertEqual(result.must_visit_unmet_ids, ("SYN-A",))
        self.assertIn(C.C_MUST_VISIT_UNMET, codes_of(result))
        self.assertFalse(result.future_hard_constraints_passed)
        self.assertFalse(result.formally_passed)
        self.assertFalse(result.return_only_eligible)

    def test_same_actual_times_different_results_differ(self):
        completed = calculate(self._request("completed"))
        left_early = calculate(self._request("left_early"))
        self.assertEqual(
            [s.start_sod for s in completed.segments], [s.start_sod for s in left_early.segments]
        )
        self.assertNotEqual(completed.must_visit_satisfied_ids, left_early.must_visit_satisfied_ids)


class PaymentTests(unittest.TestCase):
    """已付不重复收标准票；移除的已付景点仍算已付。"""

    def test_paid_future_visit_is_not_charged_standard_price_again(self):
        result = calculate(
            F.remaining_request(
                order=("SYN-A", "SYN-B"),
                current_sod=35100,
                current_location_id="SYN-O0",
                payments=(Payment("SYN-A", Money.known(3000)),),
                candidates=("SYN-A", "SYN-B"),
                must_visit=("SYN-A",),
                budget_cents=5000,
            )
        )
        self.assertEqual(result.paid_total_cents, 3000)
        self.assertEqual(result.future_due_total_cents, 0)
        self.assertEqual(result.cumulative_ticket_cents, 3000)
        self.assertEqual(
            [(line.node_id, line.source, line.cents) for line in result.ticket_lines],
            [("SYN-A", "paid", 3000), ("SYN-B", "standard", 0)],
        )

    def test_removed_paid_attraction_still_counts_as_paid(self):
        result = calculate(
            F.remaining_request(
                order=("SYN-B",),
                current_sod=35100,
                current_location_id="SYN-O0",
                payments=(Payment("SYN-C", Money.known(4500)),),
                candidates=("SYN-B",),
                must_visit=(),
                budget_cents=5000,
            )
        )
        self.assertEqual(result.paid_total_cents, 4500)
        self.assertEqual(result.cumulative_ticket_cents, 4500)
        self.assertTrue(result.budget_passed)
        self.assertEqual(
            [(line.node_id, line.source, line.cents) for line in result.ticket_lines],
            [("SYN-C", "paid", 4500), ("SYN-B", "standard", 0)],
        )

    def test_unknown_paid_amount_blocks_full_calculation(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=57600,
                current_location_id="SYN-E",
                visits=(VisitRecord("SYN-E", result="completed"),),
                payments=(Payment("SYN-E", Money.unknown()),),
                budget_cents=10000,
            )
        )
        self.assertIn(C.C_PAYMENT_AMOUNT_UNKNOWN, codes_of(result))
        self.assertFalse(result.fully_calculable)
        self.assertIsNone(result.paid_total_cents)
        self.assertIsNone(result.cumulative_ticket_cents)
        self.assertIsNone(result.budget_overrun_cents)
        self.assertFalse(result.budget_passed)


class RestStateTests(unittest.TestCase):
    """已完成休息不重复安排；错过的保留偏差；已过期的需确认新条件。"""

    def _request(self, **overrides):
        params = dict(
            order=("SYN-A",),
            current_sod=32400,
            current_location_id="SYN-O0",
            candidates=("SYN-A",),
            must_visit=("SYN-A",),
            budget_cents=5000,
        )
        params.update(overrides)
        return F.remaining_request(**params)

    def test_completed_rest_is_not_scheduled_again(self):
        # 当前时刻 14:00 晚于 [43200,46800)，该休息才是已经结束的事实
        result = calculate(self._request(current_sod=50400, rests=(F.REST_NOON,), rests_done=(F.REST_NOON,)))
        self.assertIn(C.D_REST_ALREADY_DONE, deviation_codes(result))
        self.assertEqual(of_kind(result, SEG_REST), [])
        self.assertEqual(result.total_rest_seconds, 0)
        self.assertEqual(result.finish_sod, 59460)

    def test_same_rest_is_scheduled_when_not_marked_done(self):
        result = calculate(self._request(rests=(F.REST_NOON,)))
        self.assertEqual(len(of_kind(result, SEG_REST)), 1)
        self.assertEqual(result.total_rest_seconds, 3600)
        # 最早完成：先游览完 SYN-A 并返回起点，再在起点等待 1740 秒后完整休息
        self.assertEqual(result.total_wait_seconds, 1740)
        self.assertEqual(result.finish_sod, 46800)

    def test_missed_rest_is_preserved_as_history(self):
        result = calculate(self._request(current_sod=50400, rests=(), rests_missed=(F.REST_NOON,)))
        missed = [d for d in result.deviations if d.code == C.D_REST_MISSED]
        self.assertEqual(len(missed), 1)
        self.assertEqual(missed[0].seconds, 3600)
        self.assertNotIn(C.C_REST_WINDOW_IN_PAST, codes_of(result))

    def test_rest_window_already_past_requires_new_condition(self):
        result = calculate(self._request(current_sod=50400, rests=(F.REST_NOON,)))
        self.assertIn(C.C_REST_WINDOW_IN_PAST, codes_of(result))
        self.assertFalse(result.future_hard_constraints_passed)
        self.assertFalse(result.formally_passed)
        self.assertEqual(of_kind(result, SEG_REST), [])

    def test_start_point_is_current_time_without_current_activity(self):
        result = calculate(self._request())
        self.assertEqual(result.timeline_start_sod, 32400)
        self.assertEqual(result.segments[0].start_sod, 32400)


if __name__ == "__main__":
    unittest.main()
