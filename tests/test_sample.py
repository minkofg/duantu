"""T0 合成样例适配器与 HC-1～HC-5 手算交叉验证。

预期值全部来自 docs/实施/合成样例与独立手算.md，不由核算器输出反推。
"""

from __future__ import annotations

import unittest

from tests import fixtures as F
from tripcalc import (
    SEG_DRIVE,
    SEG_REST,
    SEG_VISIT,
    CurrentActivity,
    HistoryDeviation,
    Money,
    Payment,
    SEG_FIXED_ACTIVITY,
    VisitRecord,
    apply_fixture,
    calculate,
    leg_seconds,
    list_fixtures,
    load_sample,
    node_by_id,
)
from tripcalc import codes as C


class AdapterTests(unittest.TestCase):
    def test_dataset_shape(self):
        dataset = load_sample(F.SAMPLE_PATH)
        self.assertEqual(dataset.dataset_id, "SYN-DS-T0")
        self.assertEqual(dataset.dataset_version, "1.0.0")
        self.assertEqual(len(dataset.nodes), 6)
        self.assertEqual(len(dataset.legs), 30)
        kinds = [node.kind for node in dataset.nodes]
        self.assertEqual(kinds.count("origin"), 1)
        self.assertEqual(kinds.count("attraction"), 5)

    def test_directed_legs_are_complete_and_have_no_self_loops(self):
        dataset = load_sample(F.SAMPLE_PATH)
        node_ids = [node.node_id for node in dataset.nodes]
        seen = {(leg.from_node_id, leg.to_node_id) for leg in dataset.legs}
        expected = {(a, b) for a in node_ids for b in node_ids if a != b}
        self.assertEqual(seen, expected)
        for leg in dataset.legs:
            self.assertNotEqual(leg.from_node_id, leg.to_node_id)
            self.assertGreater(leg.seconds, 0)

    def test_helpers(self):
        dataset = load_sample(F.SAMPLE_PATH)
        self.assertEqual(node_by_id(dataset, "SYN-A").visit_duration.seconds, 7200)
        self.assertEqual(leg_seconds(dataset, "SYN-O0", "SYN-A"), 900)
        self.assertEqual(leg_seconds(dataset, "SYN-A", "SYN-O0"), 960)
        self.assertEqual(
            list_fixtures(dataset),
            ("FIX-MISSING-REVERSE-TRANSPORT", "FIX-UNKNOWN-TICKET-PRICE"),
        )

    def test_missing_reverse_transport_fixture_is_local_and_does_not_mutate_base(self):
        base = load_sample(F.SAMPLE_PATH)
        patched = apply_fixture(base, "FIX-MISSING-REVERSE-TRANSPORT")
        self.assertEqual(len(patched.legs), 29)
        self.assertEqual(len(base.legs), 30)
        patched_pairs = {(leg.from_node_id, leg.to_node_id) for leg in patched.legs}
        self.assertNotIn(("SYN-C", "SYN-A"), patched_pairs)
        self.assertIn(("SYN-A", "SYN-C"), patched_pairs)
        self.assertEqual(leg_seconds(patched, "SYN-A", "SYN-C"), 780)

    def test_unknown_ticket_price_fixture_keeps_zero_distinct(self):
        base = load_sample(F.SAMPLE_PATH)
        patched = apply_fixture(base, "FIX-UNKNOWN-TICKET-PRICE")
        self.assertEqual(node_by_id(patched, "SYN-D").ticket.cents, None)
        self.assertEqual(node_by_id(base, "SYN-D").ticket.cents, 2000)
        self.assertEqual(node_by_id(patched, "SYN-B").ticket.cents, 0)
        self.assertEqual(node_by_id(patched, "SYN-B").ticket.status.value, "known")

    def test_unknown_fixture_raises(self):
        with self.assertRaises(KeyError):
            apply_fixture(load_sample(F.SAMPLE_PATH), "FIX-NOT-EXISTS")


class HandCalculatedScenarioTests(unittest.TestCase):
    """逐条复核 T0 手算 HC-1～HC-5。"""

    def test_hc1_normal_loop(self):
        result = calculate(F.initial_request())
        self.assertEqual(result.finish_sod, 53940)  # 14:59
        self.assertEqual(result.cumulative_ticket_cents, 3000)
        self.assertEqual(result.interest_score, 2)
        self.assertTrue(result.formally_passed)
        self.assertIn("调用方提供的显式快照", result.dataset_note)
        self.assertIn("不读取实时", result.dataset_note)

    def test_hc2_rest_does_not_split_visit(self):
        result = calculate(
            F.initial_request(
                order=("SYN-A",),
                candidates=("SYN-A",),
                must_visit=("SYN-A",),
                depart_sod=F.HC2_DEPART_SOD,
                rests=(F.REST_NOON,),
            )
        )
        visit = [s for s in result.segments if s.kind == SEG_VISIT]
        self.assertEqual(len(visit), 1)
        self.assertEqual((visit[0].start_sod, visit[0].end_sod), (46800, 54000))  # 13:00-15:00
        self.assertEqual(result.finish_sod, F.HC2_FINISH_SOD)

    def test_hc3_reservation_blocks_formal_pass(self):
        without = calculate(
            F.initial_request(
                order=("SYN-A", "SYN-D"),
                candidates=("SYN-A", "SYN-D"),
                must_visit=(),
                rests=(),
                budget_cents=5000,
            )
        )
        self.assertEqual(without.finish_sod, F.HC3_FINISH_SOD)  # 13:48
        self.assertEqual(without.cumulative_ticket_cents, 5000)
        self.assertTrue(without.timeline_feasible)
        self.assertFalse(without.future_hard_constraints_passed)
        self.assertFalse(without.formally_passed)
        self.assertIn(C.C_RESERVATION_NOT_CONFIRMED, [c.code for c in without.conflicts])

        with_reservation = calculate(
            F.initial_request(
                order=("SYN-A", "SYN-D"),
                candidates=("SYN-A", "SYN-D"),
                must_visit=(),
                reservations=("SYN-D",),
                rests=(),
                budget_cents=5000,
            )
        )
        self.assertTrue(with_reservation.formally_passed)

    def test_hc4_paid_over_budget_return_only(self):
        result = calculate(
            F.remaining_request(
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
                budget_cents=10000,
                history_deviations=(
                    HistoryDeviation(kind="overspend", detail="原条件下超支 2000 分", amount_cents=2000),
                ),
            )
        )
        self.assertEqual(result.finish_sod, 59580)  # 16:33
        self.assertEqual(result.cumulative_ticket_cents, 12000)
        self.assertEqual(result.budget_overrun_cents, 2000)
        self.assertFalse(result.budget_passed)
        self.assertTrue(result.return_only)
        self.assertFalse(result.return_only_eligible)

    def test_hc5_missing_reverse_transport(self):
        dataset = apply_fixture(load_sample(F.SAMPLE_PATH), "FIX-MISSING-REVERSE-TRANSPORT")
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
        self.assertIn(C.C_MISSING_TRANSPORT, [c.code for c in result.conflicts])
        self.assertFalse(result.fully_calculable)
        self.assertFalse(result.timeline_feasible)
        self.assertIsNone(result.finish_sod)

    def test_zero_price_and_unknown_price_are_different_outcomes(self):
        free_route = calculate(
            F.initial_request(order=("SYN-B",), candidates=("SYN-B",), must_visit=(), rests=())
        )
        self.assertTrue(free_route.fully_calculable)
        self.assertEqual(free_route.cumulative_ticket_cents, 0)
        self.assertTrue(free_route.budget_passed)

        dataset = apply_fixture(load_sample(F.SAMPLE_PATH), "FIX-UNKNOWN-TICKET-PRICE")
        unknown_route = calculate(
            F.initial_request(
                order=("SYN-D",),
                candidates=("SYN-D",),
                must_visit=(),
                rests=(),
                nodes=dataset.nodes,
                legs=dataset.legs,
            )
        )
        self.assertFalse(unknown_route.fully_calculable)
        self.assertIsNone(unknown_route.cumulative_ticket_cents)
        self.assertFalse(unknown_route.budget_passed)


if __name__ == "__main__":
    unittest.main()
