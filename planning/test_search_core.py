"""搜索核心的行为测试：基因不变量、计数与停止、缓存、复现、随机流独立。

这些测试只使用 `routesearch` 与 `tripcalc`，不依赖 Django 业务模型；
用户可观察的搜索结果与记录在 `planning.test_search_django` 中验证。
"""

from __future__ import annotations

import random
from dataclasses import replace
from pathlib import Path

from django.test import SimpleTestCase

from routesearch import (
    MODE_INITIAL,
    MODE_REMAINING,
    STATUS_FAILED,
    STATUS_NO_FEASIBLE,
    STATUS_SUCCEEDED,
    STOP_BUDGET,
    STOP_POPULATION,
    STOP_WALL_CLOCK,
    Evaluation,
    Individual,
    RouteEvaluator,
    SearchInput,
    SearchParams,
    derived_seeds,
    run_measured_search,
    input_from_dict,
    input_to_dict,
    run_search,
)
from routesearch.engine import Engine
from routesearch.evaluate import failed_evaluation, overrun_seconds
from routesearch.operators import make_random_individual, mutate, order_crossover, repair
from tripcalc import (
    CurrentActivity,
    Duration,
    ExecutionSnapshot,
    Interval,
    LegSnapshot,
    Money,
    NodeSnapshot,
    Payment,
    ValueStatus,
    VisitRecord,
    load_sample,
)

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "data" / "synthetic" / "SYN-DS-T0-v1.json"
SEED = 20261025


def sample_input(*, searchable=("SYN-A", "SYN-B", "SYN-C"), must_visit=("SYN-A",), **overrides) -> SearchInput:
    dataset = load_sample(SAMPLE)
    base = dict(
        mode=MODE_INITIAL,
        date="2026-10-24",
        origin_id="SYN-O0",
        depart_sod=35100,
        deadline_sod=64800,
        budget_cents=5000,
        interest_tags=("历史", "自然"),
        reservation_ids=(),
        rest_intervals=(),
        nodes=dataset.nodes,
        legs=dataset.legs,
        searchable_ids=tuple(searchable),
        must_visit_ids=tuple(must_visit),
        dataset_note="SYN-DS-T0/1.0.0",
        request_id="test",
    )
    base.update(overrides)
    return SearchInput(**base)


class GeneInvariantTests(SimpleTestCase):
    """多固定种子下，基因始终唯一、必去保留、历史事实不进入基因。"""

    def test_permutation_is_always_a_unique_full_arrangement(self):
        searchable = ("SYN-A", "SYN-B", "SYN-C", "SYN-D")
        search_input = sample_input(searchable=searchable, must_visit=("SYN-A", "SYN-D"))
        for seed in (1, 2, 3, 17, 20261025):
            rng = random.Random(seed)
            for _ in range(30):
                individual = make_random_individual(rng, searchable, ("SYN-A", "SYN-D"))
                for _ in range(3):
                    individual = mutate(rng, individual, SearchParams(mutation_rate=1.0))
                    individual = repair(individual, searchable, ("SYN-A", "SYN-D"))
                self.assertEqual(sorted(individual.permutation), sorted(searchable))
                self.assertEqual(len(set(individual.permutation)), len(searchable))
                self.assertTrue(set(individual.selected) <= set(searchable))

    def test_must_visit_selection_is_always_kept(self):
        searchable = ("SYN-A", "SYN-B", "SYN-C")
        must = ("SYN-A", "SYN-B")
        rng = random.Random(SEED)
        for _ in range(200):
            individual = make_random_individual(rng, searchable, must)
            individual = mutate(rng, individual, SearchParams(mutation_rate=1.0))
            individual = repair(individual, searchable, must)
            self.assertTrue(set(must) <= set(individual.selected))
            self.assertTrue(set(must) <= set(individual.route))

    def test_selection_bits_are_bound_to_ids_not_positions(self):
        searchable = ("SYN-A", "SYN-B", "SYN-C")
        individual = Individual(permutation=searchable, selected=frozenset({"SYN-C"}))
        swapped = replace(individual, permutation=("SYN-C", "SYN-A", "SYN-B"))
        self.assertEqual(swapped.route, ("SYN-C",))
        self.assertEqual(individual.route, ("SYN-C",))

    def test_order_crossover_keeps_a_valid_arrangement(self):
        rng = random.Random(SEED)
        first = Individual(permutation=("A", "B", "C", "D"), selected=frozenset({"A"}))
        second = Individual(permutation=("D", "C", "B", "A"), selected=frozenset({"D"}))
        for _ in range(50):
            child = order_crossover(rng, first, second)
            self.assertEqual(sorted(child), ["A", "B", "C", "D"])

    def test_visited_and_current_activity_never_enter_the_genes(self):
        dataset = load_sample(SAMPLE)
        execution = ExecutionSnapshot(
            current_sod=46800,
            current_location_id="SYN-A",
            visits=(
                VisitRecord(node_id="SYN-B", arrive_sod=36300, visit_start_sod=36300, leave_sod=41700, result="completed"),
                VisitRecord(node_id="SYN-A", arrive_sod=43200, visit_start_sod=43200),
            ),
            current_activity=CurrentActivity(node_id="SYN-A", visit_start_sod=43200, estimated_leave_sod=50400),
        )
        search_input = sample_input(
            mode=MODE_REMAINING,
            searchable=("SYN-C", "SYN-D"),
            must_visit=(),
            execution=execution,
        )
        outcome = run_search(search_input, SearchParams(population=12, max_generations=5), seed=SEED)
        for individual in (outcome.best,):
            if individual is not None:
                self.assertNotIn("SYN-A", individual.permutation)
                self.assertNotIn("SYN-B", individual.permutation)


class CountingAndStopTests(SimpleTestCase):
    """A14：计数、缓存、预算与停止原因。"""

    def test_cache_hits_do_not_exceed_the_submission_budget(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B"), must_visit=())
        params = SearchParams(population=20, max_generations=500, max_submissions=4000)
        outcome = run_search(search_input, params, seed=SEED)

        self.assertEqual(outcome.counts["submissions"], 4000)
        self.assertLessEqual(outcome.counts["submissions"], 4000)
        self.assertEqual(
            outcome.counts["submissions"],
            outcome.counts["calculations"] + outcome.counts["cache_hits"],
        )
        self.assertGreater(outcome.counts["cache_hits"], 0)
        self.assertEqual(outcome.counts["final_verifications"], 1)
        self.assertEqual(outcome.stop_reason, STOP_BUDGET)
        self.assertEqual(outcome.status, STATUS_SUCCEEDED)

    def test_budget_smaller_than_population_stops_in_initialization(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B", "SYN-C"), must_visit=())
        params = SearchParams(population=40, max_generations=10, max_submissions=5)
        outcome = run_search(search_input, params, seed=SEED)

        self.assertEqual(outcome.counts["submissions"], 5)
        self.assertEqual(outcome.stop_reason, STOP_POPULATION)

    def test_elites_reuse_known_evaluations_without_new_submissions(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B", "SYN-C"), must_visit=("SYN-A",))
        params = SearchParams(population=12, elites=3, max_generations=5)
        outcome = run_search(search_input, params, seed=SEED)

        self.assertGreater(outcome.counts["elite_reused"], 0)
        self.assertEqual(outcome.counts["elite_evaluated"], 0)
        self.assertEqual(
            outcome.counts["submissions"],
            outcome.counts["calculations"] + outcome.counts["cache_hits"],
        )

    def test_wall_clock_stop_keeps_the_result_and_marks_the_reason(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B", "SYN-C"), must_visit=())
        params = SearchParams(population=30, max_generations=500, wall_clock_limit_seconds=0.5)

        ticks = iter([0.0] + [0.0] * 200 + [10.0] * 20000)
        outcome = Engine(search_input, params, seed=SEED, clock=lambda: next(ticks)).run()

        self.assertEqual(outcome.stop_reason, STOP_WALL_CLOCK)
        self.assertLess(outcome.counts["submissions"], 4000)
        self.assertIsNotNone(outcome.best)
        self.assertEqual(outcome.status, STATUS_SUCCEEDED)

    def test_no_feasible_route_reports_diagnosis_and_does_not_claim_exhaustion(self):
        # 截止 10:30：任何景点都来不及，但必须留下最好诊断
        search_input = sample_input(
            searchable=("SYN-A", "SYN-B", "SYN-C"), must_visit=(), deadline_sod=37800, budget_cents=100
        )
        outcome = run_search(search_input, SearchParams(population=20, max_generations=10), seed=SEED)

        self.assertEqual(outcome.status, STATUS_NO_FEASIBLE)
        self.assertIsNone(outcome.best)
        self.assertIsNone(outcome.first_feasible_submission)
        self.assertIsNotNone(outcome.best_diagnostic)
        self.assertEqual(outcome.counts["final_verifications"], 0)
        self.assertIn(outcome.stop_reason, {STOP_BUDGET, "generations_exhausted"})

    def test_final_verification_failure_blocks_the_plan(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B"), must_visit=())

        class BrokenVerifier(RouteEvaluator):
            def verify(self, order):
                self.final_verifications += 1
                return failed_evaluation(tuple(order), "复核失败（测试注入）")

        params = SearchParams(population=12, max_generations=5)
        outcome = Engine(search_input, params, seed=SEED, evaluator=BrokenVerifier(search_input)).run()

        self.assertEqual(outcome.status, STATUS_FAILED)
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.counts["final_verifications"], 1)
        self.assertIn("最终完整复核未通过", outcome.failure_reason)

    def test_final_verification_bypasses_the_cache_and_is_counted_separately(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B"), must_visit=())
        evaluator = RouteEvaluator(search_input)
        params = SearchParams(population=10, max_generations=3)
        outcome = Engine(search_input, params, seed=SEED, evaluator=evaluator).run()

        self.assertEqual(evaluator.final_verifications, 1)
        self.assertEqual(outcome.counts["final_verifications"], 1)
        # 复核不计入提交预算
        self.assertEqual(
            outcome.counts["submissions"], evaluator.submissions
        )


class CacheAndSnapshotTests(SimpleTestCase):
    """缓存只在同一完整快照与路线下复用。"""

    def test_snapshot_key_changes_with_condition_catalog_and_execution(self):
        base = sample_input()
        changed_budget = sample_input(budget_cents=9000)
        self.assertNotEqual(base.snapshot_key, changed_budget.snapshot_key)

        dataset = load_sample(SAMPLE)
        bumped = tuple(
            replace(node, ticket=Money.known((node.ticket.cents or 0) + 1000))
            if node.node_id == "SYN-A"
            else node
            for node in dataset.nodes
        )
        changed_catalog = sample_input(nodes=bumped)
        self.assertNotEqual(base.snapshot_key, changed_catalog.snapshot_key)

        execution = ExecutionSnapshot(
            current_sod=46800,
            current_location_id="SYN-A",
            visits=(VisitRecord(node_id="SYN-A", arrive_sod=43200, visit_start_sod=43200),),
            current_activity=CurrentActivity(node_id="SYN-A", visit_start_sod=43200, estimated_leave_sod=50400),
        )
        with_execution = sample_input(mode=MODE_REMAINING, execution=execution)
        self.assertNotEqual(base.snapshot_key, with_execution.snapshot_key)

    def test_route_level_cache_is_reused_within_one_snapshot(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B"), must_visit=())
        evaluator = RouteEvaluator(search_input)
        first = evaluator.evaluate(("SYN-A", "SYN-B"))
        second = evaluator.evaluate(("SYN-A", "SYN-B"))
        self.assertFalse(first.from_cache)
        self.assertTrue(second.from_cache)
        self.assertEqual(evaluator.submissions, 2)
        self.assertEqual(evaluator.calculations, 1)
        self.assertEqual(evaluator.cache_hits, 1)

    def test_a_different_snapshot_does_not_reuse_the_old_conclusion(self):
        first_input = sample_input(searchable=("SYN-A", "SYN-B"), must_visit=())
        second_input = sample_input(searchable=("SYN-A", "SYN-B"), must_visit=(), budget_cents=9999)
        first = RouteEvaluator(first_input)
        second = RouteEvaluator(second_input)
        first.evaluate(("SYN-A", "SYN-B"))
        second.evaluate(("SYN-A", "SYN-B"))
        self.assertEqual(second.calculations, 1)
        self.assertEqual(second.cache_hits, 0)


class EliteAndStopReasonTests(SimpleTestCase):
    """修正 4：真正的精英与准确的停止原因。"""

    def test_elites_are_the_best_evaluated_not_the_first_slots(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B", "SYN-C"), must_visit=())
        params = SearchParams(population=12, elites=2, max_generations=1)
        engine = Engine(search_input, params, seed=SEED)

        def individual(route):
            return Individual(permutation=("SYN-A", "SYN-B", "SYN-C"), selected=frozenset(route))

        population = [individual(("SYN-A",)), individual(("SYN-A", "SYN-B")), individual(())]
        evaluations = {}
        for rank, item in enumerate(population):
            evaluations[item.gene_key] = Evaluation(
                order=item.route,
                sort_key=(rank, 0, 0, 0, item.route),
                rank=rank,
                fully_calculable=True,
                formally_passed=rank == 0,
                interest_score=3 - rank,
                planned_count=3 - rank,
                drive_seconds=100 * rank,
                hard_violation_count=0,
                overrun_seconds=0,
                overrun_cents=0,
            )
        chosen = engine._select_elites(population, evaluations, best=None)
        self.assertEqual([item.route for item in chosen], [("SYN-A",), ("SYN-A", "SYN-B")])

    def test_historical_best_feasible_stays_in_the_elites(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B"), must_visit=())
        engine = Engine(search_input, SearchParams(population=6, elites=1), seed=SEED)
        winner = Individual(permutation=("SYN-A", "SYN-B"), selected=frozenset({"SYN-B"}))
        others = [Individual(permutation=("SYN-A", "SYN-B"), selected=frozenset({"SYN-A"}))]
        evaluations = {
            others[0].gene_key: Evaluation(
                order=others[0].route, sort_key=(1, 0, 0, 0, ()), rank=1, fully_calculable=True,
                formally_passed=False, interest_score=0, planned_count=0, drive_seconds=0,
                hard_violation_count=1, overrun_seconds=None, overrun_cents=None,
            ),
            winner.gene_key: Evaluation(
                order=winner.route, sort_key=(0, -1, -1, 100, ()), rank=0, fully_calculable=True,
                formally_passed=True, interest_score=1, planned_count=1, drive_seconds=100,
                hard_violation_count=0, overrun_seconds=0, overrun_cents=None,
            ),
        }
        chosen = engine._select_elites(others, evaluations, best=winner)
        self.assertIn(winner, chosen, "历史最好可行者不能因为不在当前种群而被丢掉")

    def test_wall_clock_first_is_not_reported_as_population_exhausted(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B", "SYN-C"), must_visit=())
        # 预算小于种群，但墙钟先到：必须报告真正先触发的条件
        params = SearchParams(population=40, max_generations=10, max_submissions=5, wall_clock_limit_seconds=0.5)
        ticks = iter([0.0] + [10.0] * 1000)
        outcome = Engine(search_input, params, seed=SEED, clock=lambda: next(ticks)).run()
        self.assertEqual(outcome.stop_reason, STOP_WALL_CLOCK)
        self.assertLess(outcome.counts["submissions"], 5)

    def test_budget_first_is_reported_as_population_exhausted(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B", "SYN-C"), must_visit=())
        params = SearchParams(population=40, max_generations=10, max_submissions=5)
        outcome = run_search(search_input, params, seed=SEED)
        self.assertEqual(outcome.stop_reason, STOP_POPULATION)
        self.assertEqual(outcome.counts["submissions"], 5)


class OverrunUnitTests(SimpleTestCase):
    """修正 5：时间惩罚只统计时间单位，金额不混入。"""

    def test_money_conflict_is_not_counted_as_seconds(self):
        search_input = sample_input(
            searchable=("SYN-A", "SYN-B", "SYN-C"),
            must_visit=(),
            deadline_sod=40000,
            budget_cents=100,
        )
        evaluator = RouteEvaluator(search_input)
        evaluation = evaluator.evaluate(("SYN-A", "SYN-B", "SYN-C"))
        result = evaluation.result
        codes = {item.code for item in result.conflicts}
        self.assertIn("DEADLINE_EXCEEDED", codes)
        self.assertIn("BUDGET_EXCEEDED", codes)

        seconds = overrun_seconds(result)
        self.assertEqual(seconds, result.deadline_overrun_seconds, "DEADLINE_EXCEEDED 不能重复累加")
        self.assertNotEqual(seconds, result.deadline_overrun_seconds + result.budget_overrun_cents)
        self.assertEqual(evaluation.overrun_cents, result.budget_overrun_cents)

    def test_unknown_time_overrun_stays_unknown(self):
        from tripcalc import CalcResult

        result = CalcResult(
            request_id="x",
            mode="initial",
            dataset_note="",
            fully_calculable=True,
            timeline_feasible=False,
            future_hard_constraints_passed=False,
            budget_passed=True,
            formally_passed=False,
            return_only=False,
            return_only_eligible=False,
        )
        self.assertIsNone(overrun_seconds(result))


class SeedRouteSeamTests(SimpleTestCase):
    """修正 6：候选初始化接缝（外部候选路线 → 固定位置替换）。"""

    def recording_evaluator(self, search_input):
        routes: list[tuple[str, ...]] = []
        evaluator = RouteEvaluator(search_input)
        original = evaluator.evaluate

        def spy(order):
            routes.append(tuple(order))
            return original(order)

        evaluator.evaluate = spy
        return evaluator, routes

    def test_valid_seed_routes_replace_fixed_positions(self):
        searchable = ("SYN-A", "SYN-B", "SYN-C")
        plain = sample_input(searchable=searchable, must_visit=("SYN-A",))
        seeded = sample_input(
            searchable=searchable,
            must_visit=("SYN-A",),
            seed_routes=(("SYN-C", "SYN-B"), ("SYN-B",)),
            seed_sources=("candidate-1", "candidate-2"),
        )
        params = SearchParams(population=8, max_generations=1, elites=0)

        plain_evaluator, plain_routes = self.recording_evaluator(plain)
        seeded_evaluator, seeded_routes = self.recording_evaluator(seeded)
        Engine(plain, params, seed=SEED, evaluator=plain_evaluator).run()
        seeded_outcome = Engine(seeded, params, seed=SEED, evaluator=seeded_evaluator).run()

        # 固定位置 2 与 3 被替换成外部候选（补全必去后的派生个体）
        self.assertEqual(seeded_routes[2], ("SYN-A", "SYN-C", "SYN-B"))
        self.assertEqual(seeded_routes[3], ("SYN-A", "SYN-B"))
        # 其余初始个体与演化随机流不变
        self.assertEqual(seeded_routes[4:8], plain_routes[4:8])
        statuses = [item["status"] for item in seeded_outcome.seed_diagnostics]
        self.assertEqual(statuses, ["repaired", "repaired"])
        self.assertEqual(seeded_outcome.seed_diagnostics[0]["added_must_visit"], ["SYN-A"])

    def test_illegal_seed_routes_are_rejected_with_diagnostics(self):
        search_input = sample_input(
            searchable=("SYN-A", "SYN-B"),
            must_visit=(),
            seed_routes=(("SYN-A", "SYN-A"), ("SYN-Z",), ("SYN-B",)),
            seed_sources=("dup", "unknown", "ok"),
        )
        params = SearchParams(population=6, max_generations=1, elites=0)
        outcome = run_search(search_input, params, seed=SEED)
        statuses = [item["status"] for item in outcome.seed_diagnostics]
        self.assertEqual(statuses, ["rejected", "rejected", "accepted"])
        self.assertIn("重复", outcome.seed_diagnostics[0]["reason"])
        self.assertIn("SYN-Z", outcome.seed_diagnostics[1]["reason"])

    def test_more_than_three_seed_routes_is_refused(self):
        with self.assertRaises(Exception):
            sample_input(
                searchable=("SYN-A", "SYN-B"),
                must_visit=(),
                seed_routes=(("SYN-A",), ("SYN-B",), ("SYN-A", "SYN-B"), ("SYN-B",)),
            )

    def test_pure_ga_still_runs_without_external_candidates(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B"), must_visit=("SYN-A",))
        outcome = run_search(search_input, SearchParams(population=10, max_generations=3), seed=SEED)
        self.assertEqual(outcome.status, STATUS_SUCCEEDED)
        self.assertEqual(outcome.seed_diagnostics, ())

    def test_seed_routes_change_the_snapshot_key(self):
        plain = sample_input(searchable=("SYN-A", "SYN-B"), must_visit=())
        seeded = sample_input(searchable=("SYN-A", "SYN-B"), must_visit=(), seed_routes=(("SYN-B",),))
        self.assertNotEqual(plain.snapshot_key, seeded.snapshot_key)


class AdapterConflictTests(SimpleTestCase):
    """修正 1：适配层阻断项必须参与评价与最终复核。"""

    def test_adapter_conflicts_block_formal_pass_in_search(self):
        search_input = sample_input(
            searchable=("SYN-A", "SYN-B"),
            must_visit=(),
            adapter_conflicts=(
                {"code": "CURRENT_ACTIVITY_NEEDS_FORECAST", "message": "缺预计离开", "node_id": "SYN-A"},
            ),
        )
        outcome = run_search(search_input, SearchParams(population=10, max_generations=3), seed=SEED)
        self.assertNotEqual(outcome.status, STATUS_SUCCEEDED)
        self.assertIsNone(outcome.best)
        self.assertEqual(outcome.counts["final_verifications"], 0)

    def test_adapter_conflicts_raise_the_violation_count_in_ranking(self):
        base = sample_input(searchable=("SYN-A", "SYN-B"), must_visit=(), deadline_sod=40000)
        blocked = sample_input(
            searchable=("SYN-A", "SYN-B"),
            must_visit=(),
            deadline_sod=40000,
            adapter_conflicts=({"code": "X", "message": "阻断", "node_id": None},),
        )
        first = RouteEvaluator(base).evaluate(("SYN-A",))
        second = RouteEvaluator(blocked).evaluate(("SYN-A",))
        self.assertGreater(second.hard_violation_count, first.hard_violation_count)
        self.assertFalse(second.formally_passed)


class SerializationTests(SimpleTestCase):
    """收尾 2：搜索输入可无损序列化 / 反序列化（重放依据）。"""

    def test_round_trip_preserves_the_whole_input(self):
        search_input = sample_input(
            searchable=("SYN-A", "SYN-B", "SYN-C"),
            must_visit=("SYN-A",),
            seed_routes=(("SYN-B",),),
            seed_sources=("candidate-1",),
            adapter_conflicts=({"code": "X", "message": "阻断", "node_id": "SYN-A"},),
        )
        payload = input_to_dict(search_input)
        restored = input_from_dict(payload)

        self.assertEqual(restored.mode, search_input.mode)
        self.assertEqual(restored.budget_cents, search_input.budget_cents)
        self.assertEqual(restored.searchable_ids, search_input.searchable_ids)
        self.assertEqual(restored.candidate_ids, search_input.candidate_ids)
        self.assertEqual(restored.must_visit_ids, search_input.must_visit_ids)
        self.assertEqual(restored.seed_routes, search_input.seed_routes)
        self.assertEqual(restored.seed_sources, search_input.seed_sources)
        self.assertEqual(restored.snapshot_key, search_input.snapshot_key)
        self.assertEqual(restored.nodes, search_input.nodes, "节点快照必须无损往返（含状态枚举）")
        self.assertEqual(restored.legs, search_input.legs)
        self.assertEqual(restored.adapter_conflicts, search_input.adapter_conflicts)
        self.assertEqual(input_to_dict(restored), payload)

    def test_round_trip_preserves_the_execution_snapshot(self):
        execution = ExecutionSnapshot(
            current_sod=46800,
            current_location_id="SYN-A",
            visits=(
                VisitRecord(node_id="SYN-B", arrive_sod=36300, visit_start_sod=36300, leave_sod=41700, result="completed"),
                VisitRecord(node_id="SYN-A", arrive_sod=43200, visit_start_sod=43200),
            ),
            payments=(Payment("SYN-B", Money.known(0)),),
            current_activity=CurrentActivity(node_id="SYN-A", visit_start_sod=43200, estimated_leave_sod=50400),
            rests_done=(Interval(43200, 46800, "固定休息"),),
            rests_missed=(Interval(57600, 59400, "补休"),),
        )
        search_input = sample_input(mode=MODE_REMAINING, searchable=("SYN-C",), must_visit=(), execution=execution)
        restored = input_from_dict(input_to_dict(search_input))
        self.assertEqual(restored.execution, execution)

    def test_replaying_a_serialized_input_reproduces_the_route(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B", "SYN-C"), must_visit=("SYN-A",))
        params = SearchParams(population=20, max_generations=8)
        first = run_search(search_input, params, seed=SEED)
        replayed = run_search(input_from_dict(input_to_dict(search_input)), params, seed=SEED)
        self.assertEqual(replayed.best.route, first.best.route)
        self.assertEqual(replayed.counts, first.counts)

    def test_enum_status_survives_as_a_value_not_a_repr(self):
        search_input = sample_input()
        payload = input_to_dict(search_input)
        statuses = {item["ticket"]["status"] for item in payload["nodes"]}
        self.assertTrue(statuses <= {"known", "unknown", "not_applicable"}, statuses)


class ReproducibilityTests(SimpleTestCase):
    """固定快照与种子可复现；局部随机流不污染全局状态。"""

    def test_same_seed_reproduces_the_same_route_and_trajectory(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B", "SYN-C", "SYN-D"), must_visit=("SYN-A",))
        params = SearchParams(population=24, max_generations=12)
        first = run_search(search_input, params, seed=SEED)
        second = run_search(search_input, params, seed=SEED)

        self.assertEqual(first.best.route, second.best.route)
        self.assertEqual(first.best_evaluation.sort_key, second.best_evaluation.sort_key)
        self.assertEqual(
            [item.as_dict() for item in first.generations],
            [item.as_dict() for item in second.generations],
        )
        self.assertEqual(first.counts, second.counts)

    def test_different_seeds_may_explore_differently_but_stay_valid(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B", "SYN-C", "SYN-D"), must_visit=("SYN-A",))
        params = SearchParams(population=24, max_generations=12)
        outcomes = [run_search(search_input, params, seed=seed) for seed in (1, 2, 3)]
        for outcome in outcomes:
            self.assertEqual(outcome.status, STATUS_SUCCEEDED)
            self.assertTrue(set(("SYN-A",)) <= set(outcome.best.route))

    def test_search_does_not_touch_the_global_random_state(self):
        random.seed(4242)
        before = random.getstate()
        search_input = sample_input(searchable=("SYN-A", "SYN-B", "SYN-C"), must_visit=())
        run_search(search_input, SearchParams(population=20, max_generations=6), seed=SEED)
        self.assertEqual(random.getstate(), before)

    def test_derived_seed_seam_is_deterministic_and_labelled(self):
        self.assertEqual(derived_seeds(SEED), derived_seeds(SEED))
        self.assertEqual(len(derived_seeds(SEED)), 3)
        self.assertEqual(len(set(derived_seeds(SEED))), 3)

    def test_measured_run_reports_duration_and_wall_clock_flag(self):
        search_input = sample_input(searchable=("SYN-A", "SYN-B"), must_visit=())
        result = run_measured_search(search_input, SearchParams(population=10, max_generations=3), seed=SEED)
        self.assertIn("duration_ms", result.measurements)
        self.assertFalse(result.measurements["wall_clock_triggered"])
        self.assertIn("不作为性能承诺", result.measurements["note"])
