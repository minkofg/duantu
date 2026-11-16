"""遗传算法搜索循环。

停止条件先到先停：评价预算、代数上限、墙钟安全上限，**报告真正先触发的那个**。
精英是**按评价选出的种群最好个体**，并保证已发现的历史最好可行者继续参与演化。
输出预算内最好可行路线；若没有可行路线，给出最好诊断并明确「预算内未发现」，
**不宣称穷尽无解**。时间上限先触发时保留已得结果并标记，不假装评价耗尽。
"""

from __future__ import annotations

import time

from .evaluate import RouteEvaluator
from .model import (
    ALGORITHM_VERSION,
    Evaluation,
    GenerationSummary,
    Individual,
    MAX_SEED_ROUTES,
    SearchInput,
    SearchOutcome,
    SearchParams,
    STATUS_FAILED,
    STATUS_NO_FEASIBLE,
    STATUS_SUCCEEDED,
    STOP_BUDGET,
    STOP_GENERATIONS,
    STOP_POPULATION,
    STOP_WALL_CLOCK,
    individual_from_route,
)
from .operators import (
    blend_selection,
    derive_from_seed_route,
    make_baseline_individual,
    make_must_visit_individual,
    make_random_individual,
    mutate,
    order_crossover,
    repair,
    tournament,
)
from .random_source import evolve_rng, init_rng


class Engine:
    """一次搜索运行。同一实例只跑一次。"""

    def __init__(
        self,
        search_input: SearchInput,
        params: SearchParams | None = None,
        *,
        seed: int = 0,
        evaluator: RouteEvaluator | None = None,
        clock=time.monotonic,
    ) -> None:
        self.input = search_input
        self.params = (params or SearchParams()).validated()
        self.seed = int(seed)
        self.evaluator = evaluator or RouteEvaluator(search_input)
        self._clock = clock

    # -- 初始种群 ---------------------------------------------------------- #
    def _initial_population(self, rng) -> tuple[list[Individual], list[dict]]:
        """先建共享随机初始种群，再用外部候选确定性替换固定位置。"""

        population: list[Individual] = []
        if not self.input.searchable_ids:
            return [Individual(permutation=(), selected=frozenset())], []
        population.append(make_baseline_individual(self.input.searchable_ids))
        population.append(make_must_visit_individual(self.input.searchable_ids, self.input.must_visit_ids))
        while len(population) < self.params.population:
            population.append(
                make_random_individual(rng, self.input.searchable_ids, self.input.must_visit_ids)
            )
        population = [
            repair(item, self.input.searchable_ids, self.input.must_visit_ids) for item in population
        ]
        diagnostics = self._apply_seed_routes(population)
        return population, diagnostics

    def _apply_seed_routes(self, population: list[Individual]) -> list[dict]:
        """候选初始化接缝：至多 3 条外部候选路线替换固定位置。

        - 非法或重复 ID 的候选被拒绝并留下诊断；
        - 缺必去的候选先补全，并标记为「补全后的派生个体」，与原候选区分；
        - 其余初始个体与演化随机流不受影响。
        """

        routes = tuple(self.input.seed_routes)[:MAX_SEED_ROUTES]
        if not routes:
            return []
        allowed = set(self.input.searchable_ids)
        must = set(self.input.searchable_must_visit_ids)
        sources = list(self.input.seed_sources) + [""] * len(routes)
        diagnostics: list[dict] = []
        for index, route in enumerate(routes):
            source = sources[index] if index < len(sources) else ""
            codes = tuple(str(code) for code in route)
            if len(set(codes)) != len(codes):
                diagnostics.append(
                    {"index": index, "source": source, "status": "rejected", "reason": "候选路线里有重复景点"}
                )
                continue
            unknown = sorted({code for code in codes if code not in allowed})
            if unknown:
                diagnostics.append(
                    {
                        "index": index,
                        "source": source,
                        "status": "rejected",
                        "reason": "候选路线包含不可搜索的景点：" + "、".join(unknown),
                    }
                )
                continue
            derived, added = derive_from_seed_route(
                codes, self.input.searchable_ids, self.input.searchable_must_visit_ids
            )
            diagnostics.append(
                {
                    "index": index,
                    "source": source,
                    "status": "repaired" if added else "accepted",
                    "route": list(codes),
                    "derived_route": list(derived.route),
                    "added_must_visit": sorted(added),
                    "note": "补全后的派生个体与原候选区分" if added else "",
                }
            )
            position = 2 + index
            if position < len(population):
                population[position] = derived
            else:
                population.append(derived)
        return diagnostics

    # -- 精英 -------------------------------------------------------------- #
    def _select_elites(
        self, population: list[Individual], evaluations: dict[tuple, Evaluation], best: Individual | None
    ) -> list[Individual]:
        """精英 = 按评价选出的种群最好个体；历史最好可行者必须继续参与演化。"""

        if self.params.elites <= 0 or not population:
            return []
        ranked = sorted(
            population,
            key=lambda item: evaluations[item.gene_key].sort_key
            if item.gene_key in evaluations
            else (9, 0, 0, 0, ()),
        )
        chosen = list(ranked[: self.params.elites])
        if best is not None and best not in chosen:
            chosen[-1] = best
        return chosen

    # -- 主循环 ------------------------------------------------------------ #
    def run(self) -> SearchOutcome:
        started = self._clock()
        params = self.params
        rng_init = init_rng(self.seed)
        rng_evolve = evolve_rng(self.seed)

        counters = {
            "submissions": 0,
            "calculations": 0,
            "cache_hits": 0,
            "elite_reused": 0,
            "elite_evaluated": 0,
            "final_verifications": 0,
            "errors": 0,
        }
        evaluations: dict[tuple, Evaluation] = {}
        best: Individual | None = None
        best_eval: Evaluation | None = None
        diagnostic: Individual | None = None
        diagnostic_eval: Evaluation | None = None
        first_feasible: int | None = None
        generations: list[GenerationSummary] = []
        stop_reason = STOP_GENERATIONS

        population, seed_diagnostics = self._initial_population(rng_init)

        def consider(individual: Individual, evaluation: Evaluation) -> None:
            nonlocal best, best_eval, diagnostic, diagnostic_eval, first_feasible
            if evaluation.formally_passed:
                if best_eval is None or evaluation.sort_key < best_eval.sort_key:
                    best, best_eval = individual, evaluation
                if first_feasible is None:
                    first_feasible = self.evaluator.submissions
            elif evaluation.rank < 3:
                if diagnostic_eval is None or evaluation.sort_key < diagnostic_eval.sort_key:
                    diagnostic, diagnostic_eval = individual, evaluation

        def budget_reached() -> bool:
            return self.evaluator.submissions >= params.max_submissions

        def time_reached() -> bool:
            return self._clock() - started >= params.wall_clock_limit_seconds

        def stop_reason_after_initial() -> str:
            if budget_reached():
                # 预算本来就小于初始种群时，这是「种群未走完」而不是「演化用尽预算」
                return STOP_POPULATION if params.max_submissions < params.population else STOP_BUDGET
            return STOP_WALL_CLOCK

        def evaluate_new(items: list[Individual]) -> bool:
            """评价一批个体；返回是否因预算或时间被中断。

            每一次评价提交都计数，**重复个体与缓存命中同样计入**；
            精英不在这里重新评价，它们在代际交接时直接沿用已知评价。
            """

            for individual in items:
                if budget_reached():
                    return True
                if time_reached():
                    return True
                evaluation = self.evaluator.evaluate(individual.route)
                evaluations[individual.gene_key] = evaluation
                consider(individual, evaluation)
            return False

        interrupted = evaluate_new(population)
        generations.append(self._summarize(0, best_eval, diagnostic_eval))
        if interrupted:
            stop_reason = stop_reason_after_initial()

        generation = 0
        while not interrupted and generation < params.max_generations:
            generation += 1
            next_population: list[Individual] = []
            for individual in self._select_elites(population, evaluations, best):
                next_population.append(individual)
                counters["elite_reused"] += 1
            while len(next_population) < params.population:
                parent_a = tournament(rng_evolve, tuple(population), evaluations, params.tournament_size)
                parent_b = tournament(rng_evolve, tuple(population), evaluations, params.tournament_size)
                if rng_evolve.random() < params.crossover_rate:
                    child = Individual(
                        permutation=order_crossover(rng_evolve, parent_a, parent_b),
                        selected=blend_selection(rng_evolve, parent_a, parent_b),
                    )
                else:
                    child = parent_a
                child = mutate(rng_evolve, child, params)
                next_population.append(repair(child, self.input.searchable_ids, self.input.must_visit_ids))

            offspring = next_population[params.elites :]
            interrupted = evaluate_new(offspring)
            population = next_population
            generations.append(self._summarize(generation, best_eval, diagnostic_eval))
            if interrupted:
                stop_reason = STOP_BUDGET if budget_reached() else STOP_WALL_CLOCK

        final_verification: Evaluation | None = None
        status = STATUS_NO_FEASIBLE
        failure_reason = ""
        if best is not None:
            final_verification = self.evaluator.verify(best.route)
            if final_verification.formally_passed:
                status = STATUS_SUCCEEDED
            else:
                status = STATUS_FAILED
                failure_reason = "最终完整复核未通过，不生成可采用方案。"

        counters["submissions"] = self.evaluator.submissions
        counters["calculations"] = self.evaluator.calculations
        counters["cache_hits"] = self.evaluator.cache_hits
        counters["final_verifications"] = self.evaluator.final_verifications
        counters["errors"] = self.evaluator.errors

        return SearchOutcome(
            status=status,
            stop_reason=stop_reason,
            seed=self.seed,
            params=params,
            algorithm_version=ALGORITHM_VERSION,
            snapshot_key=self.input.snapshot_key,
            best=best,
            best_evaluation=best_eval,
            best_diagnostic=diagnostic_eval if best is None else None,
            final_verification=final_verification,
            counts=counters,
            generations=tuple(generations),
            first_feasible_submission=first_feasible,
            history_best_key=best_eval.sort_key if best_eval is not None else None,
            duration_ms=int((self._clock() - started) * 1000),
            failure_reason=failure_reason,
            seed_diagnostics=tuple(seed_diagnostics),
        )

    # -- 逐代摘要 ---------------------------------------------------------- #
    def _summarize(self, generation: int, best_eval, diagnostic_eval) -> GenerationSummary:
        current = best_eval if best_eval is not None else diagnostic_eval
        return GenerationSummary(
            generation=generation,
            submissions=self.evaluator.submissions,
            best_rank=None if current is None else current.rank,
            best_interest=None if current is None else current.interest_score,
            best_planned=None if current is None else current.planned_count,
            best_drive_seconds=None if current is None else current.drive_seconds,
            feasible_found=0 if best_eval is None else 1,
            best_order=() if current is None else tuple(current.order),
        )


def run_search(
    search_input: SearchInput,
    params: SearchParams | None = None,
    *,
    seed: int = 0,
    evaluator: RouteEvaluator | None = None,
    clock=time.monotonic,
) -> SearchOutcome:
    """公开入口：跑一次搜索并返回结果。"""

    return Engine(search_input, params, seed=seed, evaluator=evaluator, clock=clock).run()
