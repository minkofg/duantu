"""输入校验测试：结构化错误、无副作用、确定性。"""

from __future__ import annotations

import dataclasses
import unittest

from tests import fixtures as F
from tripcalc import (
    ExecutionSnapshot,
    Interval,
    LegSnapshot,
    Money,
    ValueStatus,
    VisitRecord,
    calculate,
)
from tripcalc import codes as C


def codes_of(result):
    return sorted(error.code for error in result.errors)


class ValidationErrorTests(unittest.TestCase):
    def test_unknown_node_in_order(self):
        result = calculate(F.initial_request(order=("SYN-Z",), candidates=(), must_visit=(), rests=()))
        self.assertIn(C.E_UNKNOWN_NODE_ID, codes_of(result))

    def test_duplicate_node_in_order(self):
        result = calculate(
            F.initial_request(order=("SYN-A", "SYN-A"), candidates=("SYN-A",), must_visit=(), rests=())
        )
        self.assertIn(C.E_DUPLICATE_ORDER_ID, codes_of(result))

    def test_order_node_not_in_candidates(self):
        result = calculate(
            F.initial_request(order=("SYN-A", "SYN-B"), candidates=("SYN-A",), must_visit=(), rests=())
        )
        self.assertIn(C.E_ORDER_NOT_IN_CANDIDATES, codes_of(result))

    def test_must_visit_not_in_candidates(self):
        result = calculate(
            F.initial_request(
                order=("SYN-A",), candidates=("SYN-A", "SYN-B"), must_visit=("SYN-C",), rests=()
            )
        )
        self.assertIn(C.E_MUST_VISIT_NOT_IN_CANDIDATES, codes_of(result))

    def test_duplicate_node_id_in_snapshot(self):
        nodes = F.base_dataset().nodes + (F.base_dataset().nodes[1],)
        result = calculate(F.initial_request(nodes=nodes, rests=()))
        self.assertIn(C.E_DUPLICATE_NODE_ID, codes_of(result))

    def test_disabled_attraction_in_order(self):
        nodes = F.replace_node(F.base_dataset().nodes, "SYN-A", enabled=False)
        result = calculate(F.initial_request(nodes=nodes, rests=()))
        self.assertIn(C.E_NODE_DISABLED, codes_of(result))

    def test_origin_kind_mismatch(self):
        result = calculate(F.initial_request(origin_id="SYN-A", rests=()))
        self.assertIn(C.E_ORIGIN_KIND_MISMATCH, codes_of(result))

    def test_duplicate_directed_leg(self):
        legs = F.base_dataset().legs + (LegSnapshot("SYN-O0", "SYN-A", 999),)
        result = calculate(F.initial_request(legs=legs, rests=()))
        self.assertIn(C.E_DUPLICATE_LEG, codes_of(result))

    def test_self_loop_leg(self):
        legs = F.base_dataset().legs + (LegSnapshot("SYN-A", "SYN-A", 100),)
        result = calculate(F.initial_request(legs=legs, rests=()))
        self.assertIn(C.E_SELF_LOOP_LEG, codes_of(result))

    def test_leg_referencing_unknown_node(self):
        legs = F.base_dataset().legs + (LegSnapshot("SYN-Z", "SYN-A", 100),)
        result = calculate(F.initial_request(legs=legs, rests=()))
        self.assertIn(C.E_UNKNOWN_NODE_ID, codes_of(result))

    def test_negative_budget(self):
        result = calculate(F.initial_request(budget_cents=-1, rests=()))
        self.assertIn(C.E_NEGATIVE_VALUE, codes_of(result))

    def test_non_integer_depart_time(self):
        result = calculate(F.initial_request(depart_sod="35100", rests=()))
        self.assertIn(C.E_TYPE_ERROR, codes_of(result))

    def test_depart_after_deadline(self):
        result = calculate(F.initial_request(depart_sod=64800, deadline_sod=35100, rests=()))
        self.assertIn(C.E_INVALID_TIME_RANGE, codes_of(result))

    def test_overlapping_rest_intervals(self):
        result = calculate(
            F.initial_request(rests=(Interval(43200, 46800), Interval(45000, 48000)))
        )
        self.assertIn(C.E_REST_INTERVAL_OVERLAP, codes_of(result))

    def test_invalid_rest_interval(self):
        result = calculate(F.initial_request(rests=(Interval(46800, 43200),)))
        self.assertIn(C.E_REST_INTERVAL_INVALID, codes_of(result))

    def test_value_status_inconsistent(self):
        nodes = F.replace_node(F.base_dataset().nodes, "SYN-A", ticket=Money(ValueStatus.KNOWN, None))
        result = calculate(F.initial_request(nodes=nodes, rests=()))
        self.assertIn(C.E_VALUE_STATUS_INCONSISTENT, codes_of(result))

    def test_open_window_known_but_empty(self):
        nodes = F.replace_node(F.base_dataset().nodes, "SYN-A", open_windows=())
        result = calculate(F.initial_request(nodes=nodes, rests=()))
        self.assertIn(C.E_OPEN_WINDOW_INVALID, codes_of(result))

    def test_invalid_entry_window(self):
        nodes = F.replace_node(F.base_dataset().nodes, "SYN-A", entry_window=Interval(39600, 36000))
        result = calculate(F.initial_request(nodes=nodes, rests=()))
        self.assertIn(C.E_ENTRY_WINDOW_INVALID, codes_of(result))

    def test_invalid_date(self):
        request = dataclasses.replace(F.initial_request(rests=()), date="2026/10/24")
        result = calculate(request)
        self.assertIn(C.E_INVALID_DATE, codes_of(result))

    def test_invalid_mode(self):
        request = dataclasses.replace(F.initial_request(rests=()), mode="plan")
        result = calculate(request)
        self.assertIn(C.E_MODE_INVALID, codes_of(result))


class ExecutionStateConsistencyTests(unittest.TestCase):
    def test_initial_mode_rejects_execution_facts(self):
        request = dataclasses.replace(
            F.initial_request(rests=()),
            execution=ExecutionSnapshot(current_sod=32400, current_location_id="SYN-O0"),
        )
        result = calculate(request)
        self.assertIn(C.E_EXECUTION_NOT_ALLOWED, codes_of(result))

    def test_remaining_mode_requires_execution_facts(self):
        request = dataclasses.replace(
            F.remaining_request(order=(), current_sod=32400, current_location_id="SYN-O0"),
            execution=None,
        )
        result = calculate(request)
        self.assertIn(C.E_EXECUTION_REQUIRED, codes_of(result))

    def test_visited_attraction_cannot_reenter_pending_order(self):
        result = calculate(
            F.remaining_request(
                order=("SYN-A",),
                current_sod=43200,
                current_location_id="SYN-A",
                visits=(VisitRecord("SYN-A", result="completed"),),
                candidates=("SYN-A",),
            )
        )
        self.assertIn(C.E_VISITED_NODE_IN_ORDER, codes_of(result))

    def test_duplicate_visit_record_for_same_attraction(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=43200,
                current_location_id="SYN-A",
                visits=(
                    VisitRecord("SYN-A", result="completed"),
                    VisitRecord("SYN-A", result="left_early"),
                ),
            )
        )
        self.assertIn(C.E_DUPLICATE_VISIT_RECORD, codes_of(result))

    def test_visit_times_out_of_order(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=43200,
                current_location_id="SYN-A",
                visits=(VisitRecord("SYN-A", arrive_sod=43200, visit_start_sod=39600),),
            )
        )
        self.assertIn(C.E_VISIT_TIMES_INCONSISTENT, codes_of(result))

    def test_invalid_visit_result_value(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=43200,
                current_location_id="SYN-A",
                visits=(VisitRecord("SYN-A", result="maybe"),),
            )
        )
        self.assertIn(C.E_VISIT_RESULT_INVALID, codes_of(result))

    def test_current_activity_already_has_a_result(self):
        from tripcalc import CurrentActivity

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
                current_activity=CurrentActivity("SYN-A", 39600, 46800),
            )
        )
        self.assertIn(C.E_CURRENT_ACTIVITY_ALREADY_RESULTED, codes_of(result))

    def test_current_location_mismatch_with_current_activity(self):
        from tripcalc import CurrentActivity

        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=41400,
                current_location_id="SYN-B",
                current_activity=CurrentActivity("SYN-A", 39600, 46800),
            )
        )
        self.assertIn(C.E_CURRENT_LOCATION_MISMATCH, codes_of(result))

    def test_current_activity_inconsistent_with_current_time(self):
        from tripcalc import CurrentActivity

        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=50400,
                current_location_id="SYN-A",
                current_activity=CurrentActivity("SYN-A", 39600, 46800),
            )
        )
        self.assertIn(C.E_CURRENT_ACTIVITY_INCONSISTENT, codes_of(result))

    def test_current_activity_cannot_be_in_pending_order(self):
        from tripcalc import CurrentActivity

        result = calculate(
            F.remaining_request(
                order=("SYN-A",),
                current_sod=41400,
                current_location_id="SYN-A",
                candidates=("SYN-A",),
                current_activity=CurrentActivity("SYN-A", 39600, 46800),
            )
        )
        self.assertIn(C.E_CURRENT_ACTIVITY_IN_ORDER, codes_of(result))

    def test_current_location_unknown(self):
        result = calculate(
            F.remaining_request(order=(), current_sod=32400, current_location_id="SYN-Z")
        )
        self.assertIn(C.E_CURRENT_LOCATION_UNKNOWN, codes_of(result))

    def test_duplicate_payment_for_same_attraction(self):
        from tripcalc import Payment

        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=57600,
                current_location_id="SYN-E",
                payments=(Payment("SYN-E", Money.known(100)), Payment("SYN-E", Money.known(200))),
            )
        )
        self.assertIn(C.E_DUPLICATE_PAYMENT, codes_of(result))

    def test_payment_for_unknown_node(self):
        from tripcalc import Payment

        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=57600,
                current_location_id="SYN-E",
                payments=(Payment("SYN-Z", Money.known(100)),),
            )
        )
        self.assertIn(C.E_PAYMENT_UNKNOWN_NODE, codes_of(result))

    def test_overlapping_completed_rests(self):
        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=50400,
                current_location_id="SYN-O0",
                rests_done=(Interval(43200, 46800), Interval(45000, 48000)),
            )
        )
        self.assertIn(C.E_REST_DONE_OVERLAP, codes_of(result))

    def test_invalid_history_deviation(self):
        from tripcalc import HistoryDeviation

        result = calculate(
            F.remaining_request(
                order=(),
                current_sod=32400,
                current_location_id="SYN-O0",
                history_deviations=(HistoryDeviation(kind="", detail="", amount_cents=-5),),
            )
        )
        self.assertIn(C.E_HISTORY_DEVIATION_INVALID, codes_of(result))


class ErrorResultShapeTests(unittest.TestCase):
    def test_error_result_is_blank_and_not_silently_zero(self):
        result = calculate(F.initial_request(order=("SYN-Z",), candidates=(), must_visit=(), rests=()))
        self.assertTrue(result.errors)
        self.assertEqual(result.conflicts, ())
        self.assertFalse(result.fully_calculable)
        self.assertFalse(result.timeline_feasible)
        self.assertFalse(result.future_hard_constraints_passed)
        self.assertFalse(result.budget_passed)
        self.assertFalse(result.formally_passed)
        self.assertEqual(result.segments, ())
        self.assertIsNone(result.cumulative_ticket_cents)
        self.assertIsNone(result.finish_sod)
        self.assertIsNone(result.deadline_overrun_seconds)

    def test_non_request_input_raises_type_error(self):
        with self.assertRaises(TypeError):
            calculate({"mode": "initial"})


class PurityTests(unittest.TestCase):
    def test_input_object_is_not_modified(self):
        request = F.initial_request()
        before = repr(request)
        calculate(request)
        self.assertEqual(repr(request), before)

    def test_input_dataclasses_are_frozen(self):
        request = F.initial_request()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            request.order = ()

    def test_same_input_gives_identical_result(self):
        request = F.initial_request()
        self.assertEqual(calculate(request), calculate(request))

    def test_result_is_not_shared_between_calls(self):
        first = calculate(F.initial_request())
        second = calculate(F.initial_request())
        self.assertIsNot(first, second)
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
