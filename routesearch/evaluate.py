"""评价：把一条路线交给统一核算并给出排序键；计数与缓存都在这里。

计数口径（三个数分别记录，互不混同）：

- `submissions`：每一次评价提交都计数，**包括重复个体与缓存命中**；
- `calculations`：真正调用统一核算的次数；
- `cache_hits`：命中缓存的次数（`submissions = calculations + cache_hits`）；
- `final_verifications`：绕过缓存的独立最终复核次数，单独记录，不计入 `submissions`。

缓存键 = `(快照指纹, 用途, 路线)`：只有同一完整条件/资料/执行快照与同一路线才复用。
"""

from __future__ import annotations

from dataclasses import replace

from tripcalc import CalcRequest, CalcResult, calculate
from tripcalc import codes as C

from .model import Evaluation, MODE_REMAINING, SearchInput

INF = float("inf")

#: 明确以**秒**为单位的冲突码。金额类冲突（如 BUDGET_EXCEEDED）不能混进时间惩罚。
TIME_CONFLICT_CODES = frozenset(
    {
        C.C_VISIT_WINDOW_IMPOSSIBLE,
        C.C_LAST_ENTRY_EXCEEDED,
        C.C_ENTRY_WINDOW_MISSED,
        C.C_REST_PLACEMENT_IMPOSSIBLE,
        C.C_REST_WINDOW_IN_PAST,
        C.C_DEADLINE_EXCEEDED,
        C.C_CURRENT_ACTIVITY_LEAVE_TOO_EARLY,
    }
)
#: 明确以**分**为单位的冲突码，单独由 `budget_overrun_cents` 表达。
MONEY_CONFLICT_CODES = frozenset({C.C_BUDGET_EXCEEDED})


def _worst_for_less(value: int | None):
    """越小越好的数值缺失时按最差处理，不补 0。"""

    return INF if value is None else value


def _worst_for_more(value: int | None):
    """越大越好的数值缺失时按最差处理，不补 0。"""

    return -INF if value is None else -value


def overrun_seconds(result: CalcResult) -> int | None:
    """时间超限秒总和（只统计有明确时间单位的冲突）。

    - 优先使用核算器给出的 `deadline_overrun_seconds`，并**跳过** `DEADLINE_EXCEEDED`
      冲突本身，避免同一个超时被累加两次；
    - 其余只从 `TIME_CONFLICT_CODES` 里取同时给出整数 `expected` 与 `actual` 的秒差；
    - 金额类冲突（`BUDGET_EXCEEDED` 等）**不参与**时间惩罚，由 `budget_overrun_cents` 单独表达；
    - 拿不到任何时差时返回 `None`（未知，不补 0）。
    """

    total = 0
    found = False
    if result.deadline_overrun_seconds is not None:
        total += int(result.deadline_overrun_seconds)
        found = True
    for conflict in result.conflicts:
        if conflict.code == C.C_DEADLINE_EXCEEDED:
            continue
        if conflict.code not in TIME_CONFLICT_CODES:
            continue
        expected, actual = conflict.expected, conflict.actual
        if isinstance(expected, bool) or isinstance(actual, bool):
            continue
        if isinstance(expected, int) and isinstance(actual, int):
            total += abs(actual - expected)
            found = True
    return total if found else None


def apply_adapter_conflicts(result: CalcResult, adapter_conflicts) -> tuple[bool, int]:
    """适配层阻断项：让评价与最终复核都看到它们。

    返回 `(formally_passed, 附加违反项数)`。适配层冲突属于硬约束阻断，
    不能只在采用阶段才发现。
    """

    extra = len(tuple(adapter_conflicts or ()))
    if extra == 0:
        return bool(result.formally_passed), 0
    return False, extra


def applicable_conflicts(search_input: SearchInput, order) -> tuple[dict, ...]:
    """该条路线**实际适用**的适配层阻断项。

    = 全局适配项 + 命中本路线节点的逐节点资料完备性/闭馆项。
    逐节点项按路线成员判定，所以一个坏的可选候选没被选中时，不会拖垮另一条正常可行路线。
    """

    items = tuple(dict(item) for item in (search_input.adapter_conflicts or ()))
    if not search_input.node_blocks:
        return items
    codes = set(search_input.fixed_order) | {str(code) for code in order} | {str(search_input.origin_id)}
    per_route = tuple(
        dict(item) for node_id, item in search_input.node_blocks if str(node_id) in codes
    )
    return items + per_route


def build_sort_key(result: CalcResult, order: tuple[str, ...], *, adapter_conflicts=()) -> tuple:
    """可行优先；依次最大兴趣分、最大景点数、最小交通秒。

    可完整核算但不可行者按 P06 启发式：违反项数、时间超限秒总和、预算超限分。
    不能完整核算者排最后。缺失值按最差处理，**未知不补零**。
    适配层阻断项（缺预测、预约日期失效等）计入违反项数，使它们真正影响排序与通过判定。
    最后用路线字典序打平，只保证可复现，不替代业务目标。
    """

    if not result.fully_calculable:
        return (2, 0, 0, 0, tuple(order))

    passed, extra_violations = apply_adapter_conflicts(result, adapter_conflicts)
    if passed:
        return (
            0,
            _worst_for_more(result.interest_score),
            _worst_for_more(len(result.planned_node_ids)),
            _worst_for_less(result.total_drive_seconds),
            tuple(order),
        )

    violations = result.hard_violation_count + extra_violations
    return (
        1,
        _worst_for_less(violations),
        _worst_for_less(overrun_seconds(result)),
        _worst_for_less(result.budget_overrun_cents),
        tuple(order),
    )


def to_evaluation(
    order: tuple[str, ...], result: CalcResult, *, from_cache: bool = False, adapter_conflicts=()
) -> Evaluation:
    key = build_sort_key(result, tuple(order), adapter_conflicts=adapter_conflicts)
    passed, extra_violations = apply_adapter_conflicts(result, adapter_conflicts)
    return Evaluation(
        order=tuple(order),
        sort_key=key,
        rank=key[0],
        fully_calculable=bool(result.fully_calculable),
        formally_passed=bool(passed),
        interest_score=result.interest_score,
        planned_count=len(result.planned_node_ids),
        drive_seconds=result.total_drive_seconds,
        hard_violation_count=(
            result.hard_violation_count + extra_violations if result.fully_calculable else None
        ),
        overrun_seconds=overrun_seconds(result) if result.fully_calculable else None,
        overrun_cents=result.budget_overrun_cents if result.fully_calculable else None,
        result=result,
        from_cache=from_cache,
        adapter_conflicts=tuple(dict(item) for item in (adapter_conflicts or ())),
    )


def failed_evaluation(order: tuple[str, ...], error: str) -> Evaluation:
    """核算入口本身失败：不冒充任何目标值。"""

    return Evaluation(
        order=tuple(order),
        sort_key=(3, 0, 0, 0, tuple(order)),
        rank=3,
        fully_calculable=False,
        formally_passed=False,
        interest_score=None,
        planned_count=None,
        drive_seconds=None,
        hard_violation_count=None,
        overrun_seconds=None,
        overrun_cents=None,
        result=None,
        from_cache=False,
        error=str(error),
    )


def build_request(search_input: SearchInput, order) -> CalcRequest:
    """把搜索输入与一条路线投影成统一核算的显式请求。

    这是**纯投影**：字段与 `planning.calc_adapter.build_request` 一一对应，
    核算规则仍然只有 `tripcalc.calculate` 一处。
    """

    full_order = tuple(search_input.fixed_order) + tuple(order)
    return CalcRequest(
        request_id=f"{search_input.request_id}:{search_input.snapshot_key[:12]}:{'-'.join(full_order) or 'empty'}",
        mode=search_input.mode,
        date=search_input.date,
        origin_id=search_input.origin_id,
        depart_sod=search_input.depart_sod,
        deadline_sod=search_input.deadline_sod,
        budget_cents=search_input.budget_cents,
        # 完整候选与完整必去要求都进入核算；可变基因只是它们的一个子集
        candidate_ids=tuple(search_input.candidate_ids),
        must_visit_ids=tuple(search_input.must_visit_ids),
        interest_tags=tuple(search_input.interest_tags),
        confirmed_reservation_ids=tuple(search_input.reservation_ids),
        rest_intervals=tuple(search_input.rest_intervals),
        nodes=tuple(search_input.nodes),
        legs=tuple(search_input.legs),
        order=full_order,
        execution=search_input.execution,
        destination_id=search_input.destination_id,
        allow_empty_day=search_input.allow_empty_day,
    )


class RouteEvaluator:
    """把路线交给统一核算；计数与缓存都在这里。"""

    def __init__(self, search_input: SearchInput, calculator=None) -> None:
        self.input = search_input
        self._calculate = calculator or calculate
        self._cache: dict[tuple, Evaluation] = {}
        self.submissions = 0
        self.calculations = 0
        self.cache_hits = 0
        self.final_verifications = 0
        self.errors = 0

    # -- 请求构造 ---------------------------------------------------------- #
    def build_request(self, order) -> CalcRequest:
        return build_request(self.input, order)

    def _cache_key(self, order) -> tuple:
        return (self.input.snapshot_key, self.input.mode, tuple(order))

    # -- 评价 -------------------------------------------------------------- #
    def evaluate(self, order) -> Evaluation:
        """一次评价提交：重复个体与缓存命中都计入 submissions。"""

        order = tuple(order)
        self.submissions += 1
        key = self._cache_key(order)
        cached = self._cache.get(key)
        if cached is not None:
            self.cache_hits += 1
            return replace(cached, from_cache=True)
        self.calculations += 1
        evaluation = self._calculate_once(order)
        self._cache[key] = evaluation
        return evaluation

    def verify(self, order) -> Evaluation:
        """绕过缓存的独立最终复核：单独计数，不计入 submissions。"""

        order = tuple(order)
        self.final_verifications += 1
        return self._calculate_once(order)

    def _calculate_once(self, order: tuple[str, ...]) -> Evaluation:
        try:
            result = self._calculate(self.build_request(order))
        except Exception as exc:  # noqa: BLE001 - 核算入口异常不能让搜索崩掉
            self.errors += 1
            return failed_evaluation(order, f"{type(exc).__name__}: {exc}")
        return to_evaluation(
            order, result, adapter_conflicts=applicable_conflicts(self.input, order)
        )

    # -- 计数 -------------------------------------------------------------- #
    def counts(self) -> dict:
        return {
            "submissions": self.submissions,
            "calculations": self.calculations,
            "cache_hits": self.cache_hits,
            "final_verifications": self.final_verifications,
            "errors": self.errors,
            "cache_entries": len(self._cache),
        }

    @property
    def is_remaining(self) -> bool:
        return self.input.mode == MODE_REMAINING
