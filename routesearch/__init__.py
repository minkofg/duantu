"""遗传算法搜索核心（自行实现，无 ORM、无网络）。

用法：

    from routesearch import SearchInput, SearchParams, run_search

    outcome = run_search(search_input, SearchParams(), seed=20261025)
    print(outcome.status, outcome.stop_reason, outcome.counts)

本包只依赖标准库与 `tripcalc`；Django 侧负责把当前条件/资料/执行事实编译成
不可变的 `SearchInput`，并把结果接到既有的预览/采用协议。
"""

from __future__ import annotations

from .engine import Engine, run_search
from .evaluate import RouteEvaluator, build_request, build_sort_key, overrun_seconds, to_evaluation
from .model import (
    ALGORITHM_VERSION,
    DEFAULT_PARAMS,
    Evaluation,
    GenerationSummary,
    Individual,
    LEGACY_ALGORITHM_VERSIONS,
    MODE_INITIAL,
    MODE_REMAINING,
    SOURCE_DEVELOPMENT,
    SOURCE_MANUAL,
    STATUS_FAILED,
    STATUS_NO_FEASIBLE,
    STATUS_SUCCEEDED,
    STOP_BUDGET,
    STOP_GENERATIONS,
    STOP_POPULATION,
    STOP_WALL_CLOCK,
    SearchInput,
    SearchOutcome,
    SearchParamError,
    SearchParams,
    determinism_note,
    individual_from_route,
)
from .operators import derive_from_seed_route
from .random_source import derived_seeds, evolve_rng, init_rng, seed_source_label
from .runner import PARAM_LIMITS, RunResult, run_measured_search
from .serialize import SCHEMA_VERSION, input_from_dict, input_to_dict

__all__ = [
    "ALGORITHM_VERSION",
    "DEFAULT_PARAMS",
    "Engine",
    "Evaluation",
    "GenerationSummary",
    "Individual",
    "LEGACY_ALGORITHM_VERSIONS",
    "MODE_INITIAL",
    "MODE_REMAINING",
    "PARAM_LIMITS",
    "RouteEvaluator",
    "RunResult",
    "SOURCE_DEVELOPMENT",
    "SOURCE_MANUAL",
    "STATUS_FAILED",
    "STATUS_NO_FEASIBLE",
    "STATUS_SUCCEEDED",
    "STOP_BUDGET",
    "STOP_GENERATIONS",
    "STOP_POPULATION",
    "STOP_WALL_CLOCK",
    "SearchInput",
    "SearchOutcome",
    "SearchParamError",
    "SearchParams",
    "SCHEMA_VERSION",
    "determinism_note",
    "input_from_dict",
    "input_to_dict",
    "build_request",
    "build_sort_key",
    "derive_from_seed_route",
    "derived_seeds",
    "evolve_rng",
    "individual_from_route",
    "init_rng",
    "overrun_seconds",
    "run_measured_search",
    "run_search",
    "seed_source_label",
    "to_evaluation",
]
