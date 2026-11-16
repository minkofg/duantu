"""遗传算法搜索核心的不可变数据模型。

本包不导入 Django、不访问数据库、不发起网络请求；只依赖标准库与 `tripcalc`。
所有输入输出都是不可变数据类，搜索过程不修改调用方对象，也不读写全局随机状态。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

from tripcalc import CalcResult, ExecutionSnapshot, Interval, LegSnapshot, NodeSnapshot

ALGORITHM_VERSION = "ga-1.1.0"

#: 历史算法版本的确定性限制（如实标注，不把差异伪装成通过）。
#:
#: `ga-1.0.0`：`blend_selection` 用 `set` 的迭代顺序给每个景点分配随机数，
#: 该顺序受 Python hash 随机化（`PYTHONHASHSEED`）影响；当时也没有记录进程的 hash seed，
#: 因此那批运行记录的随机绑定顺序**无法复原**，同一 seed 在不同进程可能给出不同轨迹。
#: 旧快照仍能解析、仍可做「实际重放对比」，但不承诺与当年逐位一致。
LEGACY_ALGORITHM_VERSIONS = {
    "ga-1.0.0": (
        "旧版本的选择位随机数按集合迭代顺序绑定，受 PYTHONHASHSEED 影响，跨进程不可复现；"
        "当年未记录 hash seed，无法精确复原该批记录，只能做实际重放对比。"
    ),
}


def determinism_note(version: str) -> str:
    """给某个算法版本一句如实的确定性口径。"""

    text = str(version or "")
    if text in LEGACY_ALGORITHM_VERSIONS:
        return LEGACY_ALGORITHM_VERSIONS[text]
    if text == ALGORITHM_VERSION:
        return "选择位随机数按候选ID稳定顺序绑定，跨进程（不同 PYTHONHASHSEED）同输入同 seed 可复现。"
    return "未知算法版本：无法声明其确定性范围。"

#: 候选初始化接缝允许的最大外部候选数（P07：至多 3 个）
MAX_SEED_ROUTES = 3

MODE_INITIAL = "initial"
MODE_REMAINING = "remaining"

STATUS_SUCCEEDED = "succeeded"
STATUS_NO_FEASIBLE = "no_feasible"
STATUS_FAILED = "failed"

STOP_BUDGET = "budget_exhausted"
STOP_GENERATIONS = "generations_exhausted"
STOP_WALL_CLOCK = "wall_clock_exhausted"
STOP_POPULATION = "population_exhausted"

SOURCE_MANUAL = "manual"
SOURCE_DEVELOPMENT = "development"


class SearchParamError(ValueError):
    """参数超出允许范围。"""


@dataclass(frozen=True)
class SearchParams:
    """算法参数。默认值是 P06 工程起点，不是已测最优参数。"""

    population: int = 80
    elites: int = 2
    tournament_size: int = 3
    crossover_rate: float = 0.8
    mutation_rate: float = 0.2
    max_generations: int = 60
    max_submissions: int = 4000
    # 本机实测：默认参数下最坏 73 ms（见 tools/check_search_timing.py 与证据 40）。
    # 5 秒约为实测最坏的 68 倍，只作为交互请求的安全上限；通常先触发的是评价预算。
    wall_clock_limit_seconds: float = 5.0

    def validated(self) -> "SearchParams":
        if not 2 <= self.population <= 400:
            raise SearchParamError("种群规模必须在 2 到 400 之间。")
        if not 0 <= self.elites <= self.population:
            raise SearchParamError("精英数必须在 0 到种群规模之间。")
        if not 2 <= self.tournament_size <= 20:
            raise SearchParamError("锦标赛规模必须在 2 到 20 之间。")
        if not 0.0 <= self.crossover_rate <= 1.0:
            raise SearchParamError("交叉率必须在 0 到 1 之间。")
        if not 0.0 <= self.mutation_rate <= 1.0:
            raise SearchParamError("变异率必须在 0 到 1 之间。")
        if not 1 <= self.max_generations <= 500:
            raise SearchParamError("最大代数必须在 1 到 500 之间。")
        if not 1 <= self.max_submissions <= 4000:
            raise SearchParamError("内部评价预算必须在 1 到 4000 之间，不能通过表单绕过上限。")
        if not 0.5 <= self.wall_clock_limit_seconds <= 600.0:
            raise SearchParamError("时间上限必须在 0.5 到 600 秒之间。")
        return self

    def as_dict(self) -> dict:
        return {
            "population": self.population,
            "elites": self.elites,
            "tournament_size": self.tournament_size,
            "crossover_rate": self.crossover_rate,
            "mutation_rate": self.mutation_rate,
            "max_generations": self.max_generations,
            "max_submissions": self.max_submissions,
            "wall_clock_limit_seconds": self.wall_clock_limit_seconds,
        }


DEFAULT_PARAMS = SearchParams()


@dataclass(frozen=True)
class SearchInput:
    """搜索的完整显式输入（快照边界）。

    可变基因只允许出现 `searchable_ids` 中的景点；已实际到达/已完成/中途离开的景点
    与当前活动景点都不在这里，它们由 `execution` 作为固定截面交给统一核算。
    """

    mode: str
    date: str
    origin_id: str
    depart_sod: int
    deadline_sod: int
    budget_cents: int
    interest_tags: tuple[str, ...]
    reservation_ids: tuple[str, ...]
    rest_intervals: tuple[Interval, ...]
    nodes: tuple[NodeSnapshot, ...]
    legs: tuple[LegSnapshot, ...]
    searchable_ids: tuple[str, ...]
    # 完整必去要求：可以包含不在可变基因里的景点（已访问或当前活动），
    # 由统一核算判定是否满足；基因修复只强制其中可搜索的那部分。
    must_visit_ids: tuple[str, ...] = ()
    # 完整候选清单（进入统一核算请求），默认与可变候选一致。
    candidate_ids: tuple[str, ...] = ()
    # 适配层补充的阻断项（例如当前活动缺预计离开、预约日期失效），必须参与评价与最终复核。
    adapter_conflicts: tuple[dict, ...] = ()
    # 逐节点资料完备性/闭馆阻断：`((node_id, 冲突字典), ...)`。
    # 只在该条路线**实际包含**该节点时才生效，所以坏的可选候选没被选中时不会拖垮正常路线。
    node_blocks: tuple[tuple[str, dict], ...] = ()
    # 候选初始化接缝：至多 3 条外部候选路线，确定性替换初始种群的固定位置。
    seed_routes: tuple[tuple[str, ...], ...] = ()
    seed_sources: tuple[str, ...] = ()
    fixed_order: tuple[str, ...] = ()
    execution: ExecutionSnapshot | None = None
    snapshot_key: str = ""
    dataset_note: str = ""
    request_id: str = "search"
    destination_id: str | None = None
    allow_empty_day: bool = False

    def __post_init__(self) -> None:
        if self.mode not in {MODE_INITIAL, MODE_REMAINING}:
            raise SearchParamError(f"未知的搜索用途：{self.mode}")
        duplicated = len(set(self.searchable_ids)) != len(self.searchable_ids)
        if duplicated:
            raise SearchParamError("可变候选里出现了重复景点。")
        overlap = set(self.fixed_order) & set(self.searchable_ids)
        if overlap:
            raise SearchParamError(f"固定前缀不能同时出现在可变候选里：{sorted(overlap)}")
        if not self.candidate_ids:
            object.__setattr__(self, "candidate_ids", tuple(self.searchable_ids))
        if len(self.seed_routes) > MAX_SEED_ROUTES:
            raise SearchParamError(f"候选初始化最多支持 {MAX_SEED_ROUTES} 条路线。")
        for item in self.node_blocks:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise SearchParamError("逐节点阻断项必须是 (node_id, 冲突字典) 形式。")
            if not isinstance(item[1], dict):
                raise SearchParamError("逐节点阻断项的第二个元素必须是冲突字典。")
        if not self.snapshot_key:
            object.__setattr__(self, "snapshot_key", self.computed_snapshot_key())

    @property
    def searchable_must_visit_ids(self) -> tuple[str, ...]:
        """可变基因里必须保持选中的必去景点。"""

        allowed = set(self.searchable_ids)
        return tuple(code for code in self.must_visit_ids if code in allowed)

    def computed_snapshot_key(self) -> str:
        """快照指纹：条件 + 资料 + 执行 + 预约 + 休息的稳定摘要。

        指纹变化即视为不同快照，缓存不复用。
        """

        payload = {
            "mode": self.mode,
            "date": self.date,
            "origin": self.origin_id,
            "depart": self.depart_sod,
            "deadline": self.deadline_sod,
            "budget": self.budget_cents,
            "tags": list(self.interest_tags),
            "reservations": list(self.reservation_ids),
            "rests": [[item.start_sod, item.end_sod, item.label] for item in self.rest_intervals],
            "searchable": list(self.searchable_ids),
            "candidates": list(self.candidate_ids),
            "must": list(self.must_visit_ids),
            "adapter_conflicts": [dict(item) for item in self.adapter_conflicts],
            # 逐节点阻断项参与指纹：资料完备性变化必须让缓存失效，不能复用旧的绿色评价
            "node_blocks": [[str(node_id), dict(item)] for node_id, item in self.node_blocks],
            "seed_routes": [list(route) for route in self.seed_routes],
            "fixed": list(self.fixed_order),
            "nodes": [
                {
                    "id": node.node_id,
                    "enabled": node.enabled,
                    "tags": list(node.tags),
                    "ticket": [str(node.ticket.status), node.ticket.cents],
                    "duration": [str(node.visit_duration.status), node.visit_duration.seconds],
                    "windows": [[w.start_sod, w.end_sod] for w in node.open_windows],
                    "window_status": str(node.open_windows_status),
                    "reservation": node.requires_reservation,
                    "rest_allowed": node.rest_allowed,
                    "last_entry": node.last_entry_sod,
                    "entry": None
                    if node.entry_window is None
                    else [node.entry_window.start_sod, node.entry_window.end_sod],
                }
                for node in self.nodes
            ],
            "legs": [[leg.from_node_id, leg.to_node_id, leg.seconds] for leg in self.legs],
            "execution": _execution_payload(self.execution),
        }
        if self.destination_id or self.allow_empty_day:
            payload.update(destination=self.destination_id, allow_empty_day=self.allow_empty_day)
        blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _execution_payload(execution: ExecutionSnapshot | None) -> dict | None:
    if execution is None:
        return None
    return {
        "current_sod": execution.current_sod,
        "current_location": execution.current_location_id,
        "visits": [
            [v.node_id, v.arrive_sod, v.visit_start_sod, v.leave_sod, v.result] for v in execution.visits
        ],
        "payments": [[p.node_id, str(p.amount.status), p.amount.cents] for p in execution.payments],
        "activity": None
        if execution.current_activity is None
        else [
            execution.current_activity.node_id,
            execution.current_activity.visit_start_sod,
            execution.current_activity.estimated_leave_sod,
        ],
        "rests_done": [[r.start_sod, r.end_sod] for r in execution.rests_done],
        "rests_missed": [[r.start_sod, r.end_sod] for r in execution.rests_missed],
        "deviations": [
            [d.kind, d.detail, d.node_id, d.amount_cents, d.seconds] for d in execution.history_deviations
        ],
    }


@dataclass(frozen=True)
class Individual:
    """基因：全候选唯一排列 + 按景点ID绑定的选择位。

    排列改变不会把选择位错配到另一个景点；必去景点的选择位必须保持选中。
    """

    permutation: tuple[str, ...]
    selected: frozenset[str]

    @property
    def route(self) -> tuple[str, ...]:
        return tuple(code for code in self.permutation if code in self.selected)

    @property
    def gene_key(self) -> tuple:
        return (self.permutation, tuple(sorted(self.selected)))

    def describe(self) -> dict:
        return {"permutation": list(self.permutation), "selected": sorted(self.selected)}


@dataclass(frozen=True)
class Evaluation:
    """一次评价的结论与排序依据。"""

    order: tuple[str, ...]
    sort_key: tuple
    rank: int
    fully_calculable: bool
    formally_passed: bool
    interest_score: int | None
    planned_count: int | None
    drive_seconds: int | None
    hard_violation_count: int | None
    overrun_seconds: int | None
    overrun_cents: int | None
    result: CalcResult | None = None
    from_cache: bool = False
    error: str = ""
    #: 适配层补充的阻断项（例如当前活动缺预计离开），随评价一起传递
    adapter_conflicts: tuple = ()

    def summary(self) -> dict:
        return {
            "order": list(self.order),
            "rank": self.rank,
            "fully_calculable": self.fully_calculable,
            "formally_passed": self.formally_passed,
            "interest_score": self.interest_score,
            "planned_count": self.planned_count,
            "drive_seconds": self.drive_seconds,
            "hard_violation_count": self.hard_violation_count,
            "overrun_seconds": self.overrun_seconds,
            "overrun_cents": self.overrun_cents,
            "error": self.error,
            "adapter_conflicts": [dict(item) for item in self.adapter_conflicts],
        }


@dataclass(frozen=True)
class GenerationSummary:
    generation: int
    submissions: int
    best_rank: int | None
    best_interest: int | None
    best_planned: int | None
    best_drive_seconds: int | None
    feasible_found: int
    best_order: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "generation": self.generation,
            "submissions": self.submissions,
            "best_rank": self.best_rank,
            "best_interest": self.best_interest,
            "best_planned": self.best_planned,
            "best_drive_seconds": self.best_drive_seconds,
            "feasible_found": self.feasible_found,
            "best_order": list(self.best_order),
        }


@dataclass(frozen=True)
class SearchOutcome:
    status: str
    stop_reason: str
    seed: int
    params: SearchParams
    algorithm_version: str
    snapshot_key: str
    best: Individual | None = None
    best_evaluation: Evaluation | None = None
    best_diagnostic: Evaluation | None = None
    final_verification: Evaluation | None = None
    counts: Mapping[str, int] = field(default_factory=dict)
    generations: tuple[GenerationSummary, ...] = ()
    first_feasible_submission: int | None = None
    history_best_key: tuple | None = None
    duration_ms: int = 0
    failure_reason: str = ""
    seed_diagnostics: tuple[dict, ...] = ()

    @property
    def succeeded(self) -> bool:
        return self.status == STATUS_SUCCEEDED

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "stop_reason": self.stop_reason,
            "seed": self.seed,
            "params": self.params.as_dict(),
            "algorithm_version": self.algorithm_version,
            "snapshot_key": self.snapshot_key,
            "best_order": list(self.best.route) if self.best is not None else [],
            "best": self.best.describe() if self.best is not None else None,
            "best_evaluation": self.best_evaluation.summary() if self.best_evaluation is not None else None,
            "best_diagnostic": self.best_diagnostic.summary() if self.best_diagnostic is not None else None,
            "final_verification": None
            if self.final_verification is None
            else self.final_verification.summary(),
            "counts": dict(self.counts),
            "generations": [item.as_dict() for item in self.generations],
            "first_feasible_submission": self.first_feasible_submission,
            "history_best_key": list(self.history_best_key) if self.history_best_key is not None else None,
            "duration_ms": self.duration_ms,
            "failure_reason": self.failure_reason,
            "seed_diagnostics": [dict(item) for item in self.seed_diagnostics],
        }


def individual_from_route(route: tuple[str, ...], searchable_ids: tuple[str, ...]) -> Individual:
    """把一条路线补成完整基因（未选中的候选按原顺序排在后面）。"""

    selected = frozenset(route)
    rest = tuple(code for code in searchable_ids if code not in selected)
    return Individual(permutation=tuple(route) + rest, selected=selected)


def with_selection(individual: Individual, selected) -> Individual:
    return replace(individual, selected=frozenset(selected))


__all__ = [
    "ALGORITHM_VERSION",
    "DEFAULT_PARAMS",
    "Evaluation",
    "GenerationSummary",
    "Individual",
    "LEGACY_ALGORITHM_VERSIONS",
    "MODE_INITIAL",
    "MODE_REMAINING",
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
    "determinism_note",
    "individual_from_route",
    "with_selection",
]
