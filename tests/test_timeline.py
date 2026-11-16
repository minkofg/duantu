"""初始模式时间线测试。

预期值来自 T0 独立手算与核算合同，不由核算器输出反推。
"""

from __future__ import annotations

import unittest

from tests import fixtures as F
from tripcalc import (
    SEG_DRIVE,
    SEG_FIXED_ACTIVITY,
    SEG_REST,
    SEG_VISIT,
    SEG_WAIT,
    Interval,
    Money,
    calculate,
)
from tripcalc import codes as C


def seg_desc(segment):
    if segment.kind == SEG_DRIVE:
        return (segment.kind, segment.start_sod, segment.end_sod, segment.from_node_id, segment.to_node_id)
    return (segment.kind, segment.start_sod, segment.end_sod, segment.node_id)


def of_kind(result, kind):
    return [segment for segment in result.segments if segment.kind == kind]


def codes_of(result):
    return sorted(conflict.code for conflict in result.conflicts)


class NormalLoopTests(unittest.TestCase):
    """HC-1：T0 手算的正常闭环 O0 -> A -> B -> O0。"""

    def setUp(self):
        self.result = calculate(F.initial_request())

    def test_segment_by_segment_timeline(self):
        expected = [
            (SEG_DRIVE, 35100, 36000, "SYN-O0", "SYN-A"),  # 09:45-10:00
            (SEG_VISIT, 36000, 43200, "SYN-A"),  # 10:00-12:00
            (SEG_REST, 43200, 46800, "SYN-A"),  # 12:00-13:00
            (SEG_DRIVE, 46800, 47400, "SYN-A", "SYN-B"),  # 13:00-13:10
            (SEG_VISIT, 47400, 52800, "SYN-B"),  # 13:10-14:40
            (SEG_DRIVE, 52800, 53940, "SYN-B", "SYN-O0"),  # 14:40-14:59
        ]
        self.assertEqual([seg_desc(s) for s in self.result.segments], expected)

    def test_totals(self):
        self.assertEqual(self.result.timeline_start_sod, 35100)
        self.assertEqual(self.result.return_sod, 53940)
        self.assertEqual(self.result.finish_sod, F.HC1_FINISH_SOD)
        self.assertEqual(self.result.total_drive_seconds, 900 + 600 + 1140)
        self.assertEqual(self.result.total_visit_seconds, 7200 + 5400)
        self.assertEqual(self.result.total_rest_seconds, 3600)
        self.assertEqual(self.result.total_wait_seconds, 0)

    def test_flags_and_tickets(self):
        self.assertTrue(self.result.fully_calculable)
        self.assertTrue(self.result.timeline_feasible)
        self.assertTrue(self.result.future_hard_constraints_passed)
        self.assertTrue(self.result.budget_passed)
        self.assertTrue(self.result.formally_passed)
        self.assertEqual(self.result.conflicts, ())
        self.assertEqual(self.result.errors, ())
        self.assertEqual(self.result.cumulative_ticket_cents, 3000)
        self.assertEqual(self.result.paid_total_cents, 0)
        self.assertEqual(self.result.future_due_total_cents, 3000)
        self.assertEqual(
            [(line.node_id, line.source, line.cents) for line in self.result.ticket_lines],
            [("SYN-A", "standard", 3000), ("SYN-B", "standard", 0)],
        )

    def test_interest_score_is_deduplicated_intersection_sum(self):
        self.assertEqual(self.result.interest_score, 2)
        self.assertEqual(
            [(line.node_id, line.matched_tags, line.score) for line in self.result.interest_lines],
            [("SYN-A", ("历史",), 1), ("SYN-B", ("自然",), 1)],
        )


class RestInsertionTests(unittest.TestCase):
    """A02 与休息插入：完整游览不可拆、休息只能在允许节点。"""

    def test_a02_rest_does_not_split_visit(self):
        request = F.initial_request(
            order=("SYN-A",),
            candidates=("SYN-A",),
            must_visit=("SYN-A",),
            depart_sod=F.HC2_DEPART_SOD,
            rests=(F.REST_NOON,),
        )
        result = calculate(request)
        expected = [
            (SEG_DRIVE, 40500, 41400, "SYN-O0", "SYN-A"),
            (SEG_WAIT, 41400, 43200, "SYN-A"),
            (SEG_REST, 43200, 46800, "SYN-A"),
            (SEG_VISIT, 46800, 54000, "SYN-A"),
            (SEG_DRIVE, 54000, 54960, "SYN-A", "SYN-O0"),
        ]
        self.assertEqual([seg_desc(s) for s in result.segments], expected)
        self.assertEqual(len(of_kind(result, SEG_VISIT)), 1)
        self.assertEqual(result.total_visit_seconds, 7200)
        self.assertEqual(result.total_wait_seconds, 1800)
        self.assertEqual(result.finish_sod, F.HC2_FINISH_SOD)
        self.assertTrue(result.formally_passed)

    def test_rest_falls_back_to_origin_instead_of_declaring_unsolvable(self):
        """SYN-C 不允许休息，但同一顺序仍可在起点安排这次休息。"""

        request = F.initial_request(
            order=("SYN-C",),
            candidates=("SYN-C",),
            must_visit=("SYN-C",),
            budget_cents=6000,
            rests=(F.REST_NOON,),
        )
        result = calculate(request)
        self.assertTrue(result.timeline_feasible)
        self.assertNotIn(C.C_REST_PLACEMENT_IMPOSSIBLE, codes_of(result))
        rest_segments = of_kind(result, SEG_REST)
        self.assertEqual(len(rest_segments), 1)
        self.assertEqual((rest_segments[0].start_sod, rest_segments[0].end_sod), (43200, 46800))
        self.assertEqual(rest_segments[0].node_id, "SYN-O0")
        # 46800 从起点出发 +1500 驾车 +10800 游览 +1560 返程 = 60660
        self.assertEqual(result.finish_sod, 60660)

    def test_rest_impossible_only_when_no_allowed_node_exists(self):
        nodes = F.replace_node(F.base_dataset().nodes, "SYN-O0", rest_allowed=False)
        request = F.initial_request(
            order=("SYN-C",),
            candidates=("SYN-C",),
            must_visit=("SYN-C",),
            budget_cents=6000,
            rests=(F.REST_NOON,),
            nodes=nodes,
        )
        result = calculate(request)
        self.assertIn(C.C_REST_PLACEMENT_IMPOSSIBLE, codes_of(result))
        self.assertFalse(result.timeline_feasible)
        self.assertFalse(result.formally_passed)

    def test_two_fixed_rests_are_both_placed(self):
        request = F.initial_request(rests=(F.REST_NOON, F.REST_AFTERNOON))
        result = calculate(request)
        expected = [
            (SEG_DRIVE, 35100, 36000, "SYN-O0", "SYN-A"),
            (SEG_VISIT, 36000, 43200, "SYN-A"),
            (SEG_REST, 43200, 46800, "SYN-A"),
            (SEG_DRIVE, 46800, 47400, "SYN-A", "SYN-B"),
            (SEG_WAIT, 47400, 50400, "SYN-B"),
            (SEG_REST, 50400, 52200, "SYN-B"),
            (SEG_VISIT, 52200, 57600, "SYN-B"),
            (SEG_DRIVE, 57600, 58740, "SYN-B", "SYN-O0"),
        ]
        self.assertEqual([seg_desc(s) for s in result.segments], expected)
        self.assertEqual(result.total_rest_seconds, 3600 + 1800)
        self.assertEqual(result.total_wait_seconds, 3000)
        self.assertEqual(result.finish_sod, 58740)

    def test_rest_never_overlaps_drive_or_visit(self):
        scenarios = [
            F.initial_request(),
            F.initial_request(
                order=("SYN-A",), candidates=("SYN-A",), must_visit=("SYN-A",), depart_sod=F.HC2_DEPART_SOD
            ),
            F.initial_request(rests=(F.REST_NOON, F.REST_AFTERNOON)),
            F.initial_request(
                order=("SYN-C",), candidates=("SYN-C",), must_visit=("SYN-C",), budget_cents=6000
            ),
        ]
        for request in scenarios:
            with self.subTest(order=request.order):
                result = calculate(request)
                moving = [
                    (s.start_sod, s.end_sod)
                    for s in result.segments
                    if s.kind in (SEG_DRIVE, SEG_VISIT, SEG_FIXED_ACTIVITY)
                ]
                for rest in of_kind(result, SEG_REST):
                    for start, end in moving:
                        self.assertTrue(
                            rest.end_sod <= start or rest.start_sod >= end,
                            f"休息 [{rest.start_sod},{rest.end_sod}) 与 [{start},{end}) 重叠",
                        )


class BoundaryTests(unittest.TestCase):
    """P01 半开区间边界：恰好等于时限允许，超出 1 秒不允许。"""

    def test_deadline_exactly_equal_passes(self):
        request = F.initial_request(deadline_sod=F.HC1_FINISH_SOD)
        result = calculate(request)
        self.assertEqual(result.finish_sod, F.HC1_FINISH_SOD)
        self.assertIsNone(result.deadline_overrun_seconds)
        self.assertTrue(result.future_hard_constraints_passed)
        self.assertTrue(result.formally_passed)

    def test_deadline_over_by_one_second_fails(self):
        request = F.initial_request(deadline_sod=F.HC1_FINISH_SOD - 1)
        result = calculate(request)
        self.assertTrue(result.timeline_feasible)
        self.assertFalse(result.future_hard_constraints_passed)
        self.assertFalse(result.formally_passed)
        self.assertEqual(result.deadline_overrun_seconds, 1)
        self.assertIn(C.C_DEADLINE_EXCEEDED, codes_of(result))

    def test_visit_may_end_exactly_at_closing(self):
        request = F.initial_request(
            order=("SYN-A",),
            candidates=("SYN-A",),
            must_visit=("SYN-A",),
            depart_sod=54900,
            rests=(),
        )
        result = calculate(request)
        visit = of_kind(result, SEG_VISIT)[0]
        self.assertEqual((visit.start_sod, visit.end_sod), (55800, 63000))
        self.assertTrue(result.timeline_feasible)
        self.assertTrue(result.formally_passed)
        self.assertEqual(result.finish_sod, 63960)

    def test_visit_over_closing_by_one_second_is_impossible(self):
        request = F.initial_request(
            order=("SYN-A",),
            candidates=("SYN-A",),
            must_visit=("SYN-A",),
            depart_sod=54901,
            rests=(),
        )
        result = calculate(request)
        self.assertIn(C.C_VISIT_WINDOW_IMPOSSIBLE, codes_of(result))
        self.assertFalse(result.timeline_feasible)
        self.assertIsNone(result.finish_sod)
        self.assertIsNone(result.deadline_overrun_seconds)


class OpenWindowTests(unittest.TestCase):
    """多开放窗口：整段游览必须落在同一个窗口内，等待不算游览。"""

    def _world(self, **node_kwargs):
        attraction = F.make_node("X", **node_kwargs)
        nodes, legs = F.simple_world(attraction, leg_in=3600, leg_out=3600)
        return nodes, legs

    def test_second_window_used_without_splitting(self):
        nodes, legs = self._world(windows=((28800, 32400), (46800, 54000)), duration=F.Duration.known(7200))
        request = F.initial_request(
            order=("X",),
            candidates=("X",),
            must_visit=("X",),
            rests=(),
            nodes=nodes,
            legs=legs,
            depart_sod=28800,
        )
        result = calculate(request)
        expected = [
            (SEG_DRIVE, 28800, 32400, "SYN-O0", "X"),
            (SEG_WAIT, 32400, 46800, "X"),
            (SEG_VISIT, 46800, 54000, "X"),
            (SEG_DRIVE, 54000, 57600, "X", "SYN-O0"),
        ]
        self.assertEqual([seg_desc(s) for s in result.segments], expected)
        self.assertEqual(len(of_kind(result, SEG_VISIT)), 1)
        self.assertEqual(result.total_wait_seconds, 14400)
        self.assertEqual(result.total_visit_seconds, 7200)

    def test_last_entry_limit_blocks_late_start(self):
        nodes, legs = self._world(duration=F.Duration.known(7200), last_entry_sod=52200)
        request = F.initial_request(
            order=("X",),
            candidates=("X",),
            must_visit=("X",),
            rests=(),
            nodes=nodes,
            legs=legs,
            depart_sod=48601,
        )
        result = calculate(request)
        self.assertIn(C.C_LAST_ENTRY_EXCEEDED, codes_of(result))
        self.assertFalse(result.timeline_feasible)

    def test_last_entry_limit_boundary_passes(self):
        nodes, legs = self._world(duration=F.Duration.known(7200), last_entry_sod=52200)
        request = F.initial_request(
            order=("X",),
            candidates=("X",),
            must_visit=("X",),
            rests=(),
            nodes=nodes,
            legs=legs,
            depart_sod=48600,
        )
        result = calculate(request)
        visit = of_kind(result, SEG_VISIT)[0]
        self.assertEqual((visit.start_sod, visit.end_sod), (52200, 59400))
        self.assertTrue(result.formally_passed)

    def test_entry_window_shifts_visit_start(self):
        nodes, legs = self._world(
            duration=F.Duration.known(3600), entry_window=Interval(36000, 39600, "预约入场")
        )
        request = F.initial_request(
            order=("X",),
            candidates=("X",),
            must_visit=("X",),
            rests=(),
            nodes=nodes,
            legs=legs,
            depart_sod=30600,
        )
        result = calculate(request)
        visit = of_kind(result, SEG_VISIT)[0]
        self.assertEqual((visit.start_sod, visit.end_sod), (36000, 39600))

    def test_entry_window_missed(self):
        nodes, legs = self._world(
            duration=F.Duration.known(3600), entry_window=Interval(36000, 39600, "预约入场")
        )
        request = F.initial_request(
            order=("X",),
            candidates=("X",),
            must_visit=("X",),
            rests=(),
            nodes=nodes,
            legs=legs,
            depart_sod=36000,
        )
        result = calculate(request)
        self.assertIn(C.C_ENTRY_WINDOW_MISSED, codes_of(result))
        self.assertFalse(result.timeline_feasible)


class DataAndConstraintTests(unittest.TestCase):
    """免费与未知、缺路段、必去、空路线、预算边界。"""

    def test_free_ticket_is_counted_and_not_treated_as_unknown(self):
        result = calculate(F.initial_request())
        free_lines = [line for line in result.ticket_lines if line.cents == 0]
        self.assertEqual([(line.node_id, line.source) for line in free_lines], [("SYN-B", "standard")])
        self.assertTrue(result.fully_calculable)
        self.assertEqual(result.cumulative_ticket_cents, 3000)

    def test_unknown_ticket_price_blocks_full_calculation(self):
        dataset = F.dataset_with_fixture("FIX-UNKNOWN-TICKET-PRICE")
        request = F.initial_request(
            order=("SYN-A", "SYN-D"),
            candidates=("SYN-A", "SYN-D"),
            must_visit=(),
            rests=(),
            nodes=dataset.nodes,
            legs=dataset.legs,
        )
        result = calculate(request)
        self.assertIn(C.C_MISSING_TICKET_PRICE, codes_of(result))
        self.assertFalse(result.fully_calculable)
        self.assertIsNone(result.future_due_total_cents)
        self.assertIsNone(result.cumulative_ticket_cents)
        self.assertIsNone(result.budget_overrun_cents)
        self.assertFalse(result.budget_passed)
        self.assertFalse(result.formally_passed)
        self.assertTrue(result.timeline_feasible)
        self.assertEqual(result.finish_sod, F.HC3_FINISH_SOD)

    def test_missing_reverse_transport_blocks_that_direction_only(self):
        dataset = F.dataset_with_fixture("FIX-MISSING-REVERSE-TRANSPORT")
        blocked = calculate(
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
        self.assertIn(C.C_MISSING_TRANSPORT, codes_of(blocked))
        missing = [c for c in blocked.conflicts if c.code == C.C_MISSING_TRANSPORT][0]
        self.assertEqual((missing.from_node_id, missing.to_node_id), ("SYN-C", "SYN-A"))
        self.assertFalse(blocked.fully_calculable)
        self.assertFalse(blocked.timeline_feasible)

        allowed = calculate(
            F.initial_request(
                order=("SYN-A", "SYN-C"),
                candidates=("SYN-A", "SYN-C"),
                must_visit=(),
                rests=(),
                budget_cents=8000,
                nodes=dataset.nodes,
                legs=dataset.legs,
            )
        )
        self.assertTrue(allowed.timeline_feasible)
        self.assertTrue(allowed.formally_passed)

    def test_must_visit_outside_order_is_a_hard_constraint(self):
        result = calculate(
            F.initial_request(
                order=("SYN-A", "SYN-B"),
                candidates=("SYN-A", "SYN-B", "SYN-C"),
                must_visit=("SYN-A", "SYN-C"),
                rests=(),
                budget_cents=8000,
            )
        )
        self.assertIn(C.C_MUST_VISIT_NOT_IN_ORDER, codes_of(result))
        self.assertEqual(result.must_visit_unmet_ids, ("SYN-C",))
        self.assertEqual(result.must_visit_satisfied_ids, ("SYN-A",))
        self.assertTrue(result.timeline_feasible)
        self.assertFalse(result.future_hard_constraints_passed)
        self.assertFalse(result.formally_passed)

    def test_empty_initial_route_is_not_usable(self):
        result = calculate(
            F.initial_request(order=(), candidates=(), must_visit=(), rests=(), request_id="REQ-EMPTY")
        )
        self.assertIn(C.C_EMPTY_INITIAL_ROUTE, codes_of(result))
        self.assertFalse(result.timeline_feasible)
        self.assertFalse(result.formally_passed)
        self.assertFalse(result.return_only)

    def test_budget_exactly_equal_passes(self):
        result = calculate(
            F.initial_request(
                order=("SYN-A", "SYN-D"),
                candidates=("SYN-A", "SYN-D"),
                must_visit=(),
                reservations=("SYN-D",),
                rests=(),
                budget_cents=5000,
            )
        )
        self.assertEqual(result.cumulative_ticket_cents, 5000)
        self.assertIsNone(result.budget_overrun_cents)
        self.assertTrue(result.budget_passed)
        self.assertTrue(result.formally_passed)

    def test_budget_over_by_one_cent_fails(self):
        result = calculate(
            F.initial_request(
                order=("SYN-A", "SYN-D"),
                candidates=("SYN-A", "SYN-D"),
                must_visit=(),
                reservations=("SYN-D",),
                rests=(),
                budget_cents=4999,
            )
        )
        self.assertEqual(result.budget_overrun_cents, 1)
        self.assertFalse(result.budget_passed)
        self.assertFalse(result.formally_passed)
        self.assertIn(C.C_BUDGET_EXCEEDED, codes_of(result))

    def test_reservation_not_confirmed_keeps_timeline_feasible(self):
        result = calculate(
            F.initial_request(
                order=("SYN-A", "SYN-D"),
                candidates=("SYN-A", "SYN-D"),
                must_visit=(),
                rests=(),
                budget_cents=5000,
            )
        )
        self.assertIn(C.C_RESERVATION_NOT_CONFIRMED, codes_of(result))
        self.assertTrue(result.timeline_feasible)
        self.assertTrue(result.budget_passed)
        self.assertFalse(result.future_hard_constraints_passed)
        self.assertFalse(result.formally_passed)
        self.assertEqual(result.finish_sod, F.HC3_FINISH_SOD)


if __name__ == "__main__":
    unittest.main()
