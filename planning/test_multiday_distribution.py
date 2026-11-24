"""Daily allocation expectations, using the real calculator and a synthetic road network."""

from dataclasses import replace
from datetime import date, timedelta

from django.test import SimpleTestCase

from routesearch.model import SearchInput
from tests.fixtures import complete_legs, initial_request, make_node, make_origin
from tripcalc import Duration, Money

from .multiday import _evaluator


class MultiDayDistributionTests(SimpleTestCase):
    def allocation(self, durations, *, day_count=3, hours=None, blocked=None, tickets=0, budget=10000):
        codes = tuple(f"SYN-V{index}" for index in range(len(durations)))
        nodes = (make_origin(), *(
            make_node(code, duration=Duration.known(seconds), ticket=Money.known(tickets),
                      windows=((8 * 3600, 22 * 3600),))
            for code, seconds in zip(codes, durations)
        ))
        request = replace(initial_request(
            order=(), candidates=codes, must_visit=(), interests=(), rests=(),
            depart_sod=9 * 3600, deadline_sod=18 * 3600, budget_cents=budget,
            nodes=nodes, legs=complete_legs([node.node_id for node in nodes]),
        ), destination_id="SYN-O0", allow_empty_day=True)
        days = []
        for index in range(day_count):
            day = date(2026, 11, 14) + timedelta(days=index)
            daily = replace(request, date=day.isoformat(),
                            deadline_sod=(9 + hours[index]) * 3600 if hours else request.deadline_sod)
            days.append((day, None, None, None, daily, set((blocked or {}).get(index, ()))))
        search = SearchInput(
            mode=request.mode, date=request.date, origin_id=request.origin_id,
            depart_sod=request.depart_sod, deadline_sod=request.deadline_sod,
            budget_cents=budget, interest_tags=(), reservation_ids=(), rest_intervals=(),
            nodes=nodes, legs=request.legs, searchable_ids=codes,
        )
        evaluator, allocate = _evaluator(days, search)
        return codes, evaluator, allocate

    def test_three_visits_are_shared_across_three_days(self):
        codes, _, allocate = self.allocation([7200] * 3)
        schedule = allocate(codes)
        self.assertEqual([len(day.planned_node_ids) for day in schedule], [1, 1, 1])
        self.assertTrue(all(day.formally_passed for day in schedule))
        self.assertEqual(tuple(code for day in schedule for code in day.planned_node_ids), codes)

    def test_ten_days_with_three_visits_keep_seven_free_days(self):
        codes, _, allocate = self.allocation([7200] * 3, day_count=10)
        schedule = allocate(codes)
        active = [index for index, day in enumerate(schedule) if day.planned_node_ids]
        self.assertEqual(active, [0, 1, 2])
        self.assertEqual(sum(not day.planned_node_ids for day in schedule), 7)
        self.assertEqual(tuple(code for day in schedule for code in day.planned_node_ids), codes)

    def test_workload_uses_duration_instead_of_equal_stop_counts(self):
        codes, _, allocate = self.allocation([14400, 14400, 3600, 3600], day_count=2)
        schedule = allocate(codes)
        self.assertEqual([len(day.planned_node_ids) for day in schedule], [1, 3])
        self.assertLessEqual(max(day.total_visit_seconds for day in schedule), 6 * 3600)

    def test_short_arrival_day_takes_less_than_a_full_day(self):
        codes, _, allocate = self.allocation([3600] * 4, day_count=2, hours=[3, 9])
        schedule = allocate(codes)
        self.assertEqual([len(day.planned_node_ids) for day in schedule], [1, 3])
        self.assertLessEqual(schedule[0].finish_sod, 12 * 3600)

    def test_unavailable_early_dates_can_still_use_last_day(self):
        codes, _, _ = self.allocation([3600] * 2)
        _, _, allocate = self.allocation([3600] * 2, blocked={0: codes, 1: codes})
        schedule = allocate(codes)
        self.assertEqual([day.planned_node_ids for day in schedule], [(), (), codes])
        self.assertTrue(all(day.formally_passed for day in schedule))

    def test_a_dated_booking_stays_on_its_only_available_day(self):
        codes, _, _ = self.allocation([3600] * 3)
        _, _, allocate = self.allocation([3600] * 3, blocked={0: [codes[1]], 2: [codes[1]]})
        schedule = allocate(codes)
        self.assertEqual([index for index, day in enumerate(schedule) if codes[1] in day.planned_node_ids], [1])
        self.assertEqual([len(day.planned_node_ids) for day in schedule], [1, 1, 1])

    def test_budget_is_for_the_entire_trip_even_when_visits_are_spread(self):
        codes, evaluator, _ = self.allocation([3600] * 3, tickets=500, budget=1000)
        result = evaluator.evaluate(codes).result
        self.assertFalse(result.formally_passed)
        self.assertEqual(result.cumulative_ticket_cents, 1500)
        self.assertEqual(result.conflicts[0].code, "BUDGET_EXCEEDED")

    def test_search_ranking_keeps_the_daily_spread_when_reordering_visits(self):
        codes, _, _ = self.allocation([3600] * 3)
        _, evaluator, _ = self.allocation([3600] * 3, blocked={0: codes[:2], 1: codes[:2]})
        packed = evaluator.evaluate((codes[0], codes[2], codes[1]))
        spread = evaluator.evaluate((codes[2], codes[0], codes[1]))
        self.assertTrue(packed.formally_passed)
        self.assertTrue(spread.formally_passed)
        self.assertLess(spread.sort_key, packed.sort_key)

    def test_cached_search_and_independent_verification_choose_the_same_schedule(self):
        codes, evaluator, allocate = self.allocation([3600] * 3)
        first = evaluator.evaluate(codes)
        before = tuple(day.planned_node_ids for day in allocate(codes))
        cached = evaluator.evaluate(codes)
        verified = evaluator.verify(codes)
        self.assertEqual(first.sort_key, cached.sort_key)
        self.assertEqual(first.sort_key, verified.sort_key)
        self.assertEqual(before, tuple(day.planned_node_ids for day in allocate(codes)))
        self.assertTrue(cached.from_cache)
        self.assertEqual(evaluator.counts()["final_verifications"], 1)
