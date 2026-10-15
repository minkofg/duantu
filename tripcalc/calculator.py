"""统一核算核心。

纯 Python：不依赖 Django 配置、数据库、模型 API 或地图网络。
本模块不修改调用方传入的任何对象，也不产生随机性（同输入必得同输出）。

公开入口只有 calculate(request) -> CalcResult。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import codes as C
from .model import (
    KIND_ATTRACTION,
    MODE_INITIAL,
    MODE_REMAINING,
    RESULT_COMPLETED,
    RESULT_LEFT_EARLY,
    SEG_DRIVE,
    SEG_FIXED_ACTIVITY,
    SEG_REST,
    SEG_VISIT,
    SEG_WAIT,
    CalcRequest,
    CalcResult,
    Conflict,
    Deviation,
    InterestLine,
    Interval,
    Segment,
    TicketLine,
    ValueStatus,
)

DATASET_NOTE = "统一核算只使用调用方提供的显式快照；不读取实时景点、票价或交通数据。结果反映该快照中的数据和规则，不代表实时状态。"

# 多休息指派枚举的组合上限；超过即报结构化错误，不静默退化为贪心。
REST_SEARCH_LIMIT = 500_000

# 使 future_hard_constraints_passed 为 False 的冲突码（约束违反类）。
BLOCKING_CONFLICT_CODES = frozenset(
    {
        C.C_EMPTY_INITIAL_ROUTE,
        C.C_DEADLINE_EXCEEDED,
        C.C_MUST_VISIT_NOT_IN_ORDER,
        C.C_MUST_VISIT_UNMET,
        C.C_RESERVATION_NOT_CONFIRMED,
        C.C_CURRENT_ACTIVITY_LEAVE_TOO_EARLY,
        C.C_REST_WINDOW_IN_PAST,
        C.C_VISIT_WINDOW_IMPOSSIBLE,
        C.C_REST_PLACEMENT_IMPOSSIBLE,
    }
)

# 使 fully_calculable 为 False 的冲突码（资料缺口类）。
DATA_GAP_CONFLICT_CODES = frozenset(
    {
        C.C_MISSING_TICKET_PRICE,
        C.C_MISSING_VISIT_DURATION,
        C.C_MISSING_OPEN_WINDOW,
        C.C_MISSING_TRANSPORT,
        C.C_PAYMENT_AMOUNT_UNKNOWN,
    }
)

# 一旦出现就根本无法构造时间线的冲突码。
TIMELINE_BLOCKING_CODES = frozenset(
    {
        C.C_EMPTY_INITIAL_ROUTE,
        C.C_MISSING_VISIT_DURATION,
        C.C_MISSING_OPEN_WINDOW,
        C.C_MISSING_TRANSPORT,
    }
)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _status(value: object) -> str | None:
    if isinstance(value, ValueStatus):
        return value.value
    if isinstance(value, str):
        return value
    return None


def _as_tuple(value: object) -> tuple:
    if isinstance(value, tuple):
        return value
    if isinstance(value, list):
        return tuple(value)
    return ()


# --------------------------------------------------------------------------- #
# 时间线
# --------------------------------------------------------------------------- #


@dataclass
class _Timeline:
    segments: list[Segment] = field(default_factory=list)
    gap_arrive: list[int] = field(default_factory=list)
    gap_leave: list[int] = field(default_factory=list)
    finish_sod: int | None = None
    return_sod: int | None = None
    failure: Conflict | None = None
    total_drive_seconds: int = 0
    total_wait_seconds: int = 0
    total_visit_seconds: int = 0
    total_rest_seconds: int = 0


def _build_steps(start_node: str, order: tuple[str, ...], origin_id: str):
    """把「当前位置 + 待执行顺序 + 返回起点」展开为活动序列与间隙所在节点。"""

    steps: list[tuple[str, str, str | None]] = []
    position = start_node
    for node_id in order:
        if position != node_id:
            steps.append(("drive", position, node_id))
            position = node_id
        steps.append(("visit", node_id, None))
    if position != origin_id:
        steps.append(("drive", position, origin_id))

    gap_nodes = [start_node]
    for kind, first, second in steps:
        gap_nodes.append(second if kind == "drive" else first)
    return steps, gap_nodes


def _place_visit(node, earliest_sod: int):
    """把一次完整游览放进单个开放窗口（不跨闭馆间隙拆分）。

    返回 (start, end) 或 (None, 冲突码)。
    """

    duration = node.visit_duration.seconds
    entry_blocked = False
    last_entry_blocked = False
    # 局部按开始时刻规范化，避免调用方给窗口的次序影响最早解；不修改调用方输入。
    for window in sorted(node.open_windows, key=lambda w: (w.start_sod, w.end_sod)):
        start = max(earliest_sod, window.start_sod)
        if node.entry_window is not None:
            if start >= node.entry_window.end_sod:
                entry_blocked = True
                continue
            start = max(start, node.entry_window.start_sod)
            if start >= node.entry_window.end_sod:
                entry_blocked = True
                continue
        if start + duration > window.end_sod:
            continue
        if node.last_entry_sod is not None and start > node.last_entry_sod:
            last_entry_blocked = True
            continue
        return (start, start + duration), None
    if entry_blocked:
        return None, C.C_ENTRY_WINDOW_MISSED
    if last_entry_blocked:
        return None, C.C_LAST_ENTRY_EXCEEDED
    return None, C.C_VISIT_WINDOW_IMPOSSIBLE


def _simulate(*, steps, gap_nodes, start_sod: int, origin_id: str, nodes, legs, rests_by_gap) -> _Timeline:
    timeline = _Timeline()
    moment = start_sod
    reached_origin = False

    for gap in range(len(gap_nodes)):
        node_id = gap_nodes[gap]
        timeline.gap_arrive.append(moment)

        for rest in sorted(rests_by_gap.get(gap, ()), key=lambda r: (r.start_sod, r.end_sod)):
            if moment > rest.start_sod:
                timeline.failure = Conflict(
                    code=C.C_REST_PLACEMENT_IMPOSSIBLE,
                    message=(
                        f"固定休息 [{rest.start_sod}, {rest.end_sod}) 无法完整落在允许节点 {node_id}："
                        f"到达该节点时已是 {moment}"
                    ),
                    node_id=node_id,
                    expected=rest.start_sod,
                    actual=moment,
                    detail=rest.label or None,
                )
                return timeline
            if moment < rest.start_sod:
                timeline.segments.append(
                    Segment(SEG_WAIT, moment, rest.start_sod, node_id=node_id, label="等待休息开始")
                )
                timeline.total_wait_seconds += rest.start_sod - moment
                moment = rest.start_sod
            timeline.segments.append(
                Segment(SEG_REST, moment, rest.end_sod, node_id=node_id, label=rest.label or "固定休息")
            )
            timeline.total_rest_seconds += rest.end_sod - moment
            moment = rest.end_sod

        timeline.gap_leave.append(moment)

        if gap >= len(steps):
            break

        kind, first, second = steps[gap]
        if kind == "drive":
            leg = legs[(first, second)]
            timeline.segments.append(
                Segment(SEG_DRIVE, moment, moment + leg.seconds, from_node_id=first, to_node_id=second)
            )
            timeline.total_drive_seconds += leg.seconds
            moment += leg.seconds
            if second == origin_id:
                reached_origin = True
                timeline.return_sod = moment
        else:
            node = nodes[first]
            placement, failure_code = _place_visit(node, moment)
            if placement is None:
                timeline.failure = Conflict(
                    code=failure_code,
                    message=f"{first} 的完整游览（{node.visit_duration.seconds} 秒）无法放进任何开放窗口",
                    node_id=first,
                    expected=node.visit_duration.seconds,
                    actual=moment,
                )
                return timeline
            visit_start, visit_end = placement
            if visit_start > moment:
                timeline.segments.append(Segment(SEG_WAIT, moment, visit_start, node_id=first, label="等待开放"))
                timeline.total_wait_seconds += visit_start - moment
            timeline.segments.append(Segment(SEG_VISIT, visit_start, visit_end, node_id=first))
            timeline.total_visit_seconds += visit_end - visit_start
            moment = visit_end

    timeline.finish_sod = moment
    if timeline.return_sod is None and (reached_origin or not steps):
        timeline.return_sod = moment
    return timeline


def _nondecreasing_assignments(candidate_lists, limit: int):
    """枚举非降序的间隙指派；超过上限返回 None。"""

    if not candidate_lists:
        return [()]

    results: list[tuple[int, ...]] = []
    state = {"count": 0, "exceeded": False}

    def walk(index: int, floor: int, acc: list[int]) -> None:
        if state["exceeded"]:
            return
        if index == len(candidate_lists):
            state["count"] += 1
            if state["count"] > limit:
                state["exceeded"] = True
                return
            results.append(tuple(acc))
            return
        for gap in candidate_lists[index]:
            if gap < floor:
                continue
            acc.append(gap)
            walk(index + 1, gap, acc)
            acc.pop()
            if state["exceeded"]:
                return

    walk(0, 0, [])
    return None if state["exceeded"] else results


def _group_rests(rests, assignment):
    grouped: dict[int, list[Interval]] = {}
    for rest, gap in zip(rests, assignment):
        grouped.setdefault(gap, []).append(rest)
    return grouped


# --------------------------------------------------------------------------- #
# 结果装配
# --------------------------------------------------------------------------- #


def _blank_result(request: CalcRequest, errors: tuple[Conflict, ...]) -> CalcResult:
    budget = request.budget_cents if _is_int(getattr(request, "budget_cents", None)) else 0
    deadline = request.deadline_sod if _is_int(getattr(request, "deadline_sod", None)) else 0
    mode = request.mode.value if hasattr(request.mode, "value") else str(request.mode)
    return CalcResult(
        request_id=getattr(request, "request_id", "") or "",
        mode=mode,
        dataset_note=DATASET_NOTE,
        fully_calculable=False,
        timeline_feasible=False,
        future_hard_constraints_passed=False,
        budget_passed=False,
        formally_passed=False,
        return_only=False,
        return_only_eligible=False,
        budget_cents=budget,
        deadline_sod=deadline,
        errors=errors,
    )


def calculate(request: CalcRequest) -> CalcResult:
    """统一核算入口。

    对预期内的输入问题返回带 errors 的结果，不抛异常；
    仅当 request 不是 CalcRequest 时抛 TypeError。
    """

    if not isinstance(request, CalcRequest):
        raise TypeError("calculate() 需要 CalcRequest，实际收到 %s" % type(request).__name__)

    from .validate import validate_request

    errors = validate_request(request)
    if errors:
        return _blank_result(request, errors)
    return _calculate(request)


def _calculate(request: CalcRequest) -> CalcResult:
    nodes = {node.node_id: node for node in request.nodes}
    legs = {(leg.from_node_id, leg.to_node_id): leg for leg in request.legs}
    mode = request.mode.value if hasattr(request.mode, "value") else request.mode
    execution = request.execution
    origin_id = request.origin_id
    destination_id = request.destination_id or origin_id
    planned_order = tuple(request.order)
    deadline_sod = request.deadline_sod
    budget_cents = request.budget_cents

    conflicts: list[Conflict] = []
    deviations: list[Deviation] = []

    # ---- 执行事实（仅 remaining） ----
    completed_ids: set[str] = set()
    left_early_ids: set[str] = set()
    payments: dict[str, object] = {}
    activity = None
    if mode == MODE_REMAINING and execution is not None:
        completed_ids = {
            record.node_id
            for record in execution.visits
            if (record.result.value if hasattr(record.result, "value") else record.result) == RESULT_COMPLETED
        }
        left_early_ids = {
            record.node_id
            for record in execution.visits
            if (record.result.value if hasattr(record.result, "value") else record.result) == RESULT_LEFT_EARLY
        }
        payments = {payment.node_id: payment for payment in execution.payments}
        activity = execution.current_activity
        for deviation in execution.history_deviations:
            deviations.append(
                Deviation(
                    code=C.D_HISTORY,
                    message=deviation.detail,
                    node_id=deviation.node_id,
                    amount_cents=deviation.amount_cents,
                    seconds=deviation.seconds,
                    detail=deviation.kind,
                )
            )

    # ---- 起算点 ----
    if mode == MODE_REMAINING:
        start_node = execution.current_location_id
        start_sod = execution.current_sod
        timeline_start_sod = execution.current_sod
    else:
        start_node = origin_id
        start_sod = request.depart_sod
        timeline_start_sod = request.depart_sod

    fixed_segments: list[Segment] = []
    if activity is not None:
        start_node = activity.node_id
        start_sod = activity.estimated_leave_sod
        timeline_start_sod = activity.visit_start_sod

    planned_ids = list(planned_order)
    if activity is not None:
        planned_ids.append(activity.node_id)

    # ---- 初始路线至少一景点 ----
    if mode == MODE_INITIAL and not planned_order and not request.allow_empty_day:
        conflicts.append(
            Conflict(code=C.C_EMPTY_INITIAL_ROUTE, message="初始路线至少需要包含一个景点", detail="order")
        )

    # ---- 资料完整性（计划涉及的景点） ----
    for node_id in planned_ids:
        node = nodes[node_id]
        if node.kind != KIND_ATTRACTION:
            continue
        if _status(node.ticket.status) != "known" and node_id not in payments:
            conflicts.append(
                Conflict(
                    code=C.C_MISSING_TICKET_PRICE,
                    message=f"{node_id} 的标准票价未知，不能按 0 参与核算",
                    node_id=node_id,
                    detail=_status(node.ticket.status),
                )
            )
        if _status(node.visit_duration.status) != "known":
            conflicts.append(
                Conflict(
                    code=C.C_MISSING_VISIT_DURATION,
                    message=f"{node_id} 的完整游览时长未知，不能按 0 参与核算",
                    node_id=node_id,
                    detail=_status(node.visit_duration.status),
                )
            )
        if _status(node.open_windows_status) != "known" or not node.open_windows:
            conflicts.append(
                Conflict(
                    code=C.C_MISSING_OPEN_WINDOW,
                    message=f"{node_id} 的开放窗口缺失，无法确认完整游览能否安排",
                    node_id=node_id,
                    detail=_status(node.open_windows_status),
                )
            )

    # ---- 当前活动的固定段（P09） ----
    if activity is not None:
        node = nodes[activity.node_id]
        duration = node.visit_duration.seconds
        predicted = activity.estimated_leave_sod - activity.visit_start_sod
        if _is_int(duration) and predicted < duration:
            conflicts.append(
                Conflict(
                    code=C.C_CURRENT_ACTIVITY_LEAVE_TOO_EARLY,
                    message=(
                        f"{activity.node_id} 仍在游览：预计离开 {activity.estimated_leave_sod} 减去实际开始 "
                        f"{activity.visit_start_sod} 只有 {predicted} 秒，不足以完成标准游览 {duration} 秒；"
                        "核算不偷偷把游览推迟到更晚"
                    ),
                    node_id=activity.node_id,
                    expected=duration,
                    actual=predicted,
                )
            )
        if _is_int(duration) and node.open_windows:
            # 已实际发生的部分按历史事实保留，只检查尚未发生的那一段能否落在同一个开放窗口内。
            future_from = activity.visit_start_sod
            if _is_int(execution.current_sod) and execution.current_sod > future_from:
                future_from = execution.current_sod
            fits = any(
                window.start_sod <= future_from and activity.estimated_leave_sod <= window.end_sod
                for window in node.open_windows
            )
            if not fits:
                conflicts.append(
                    Conflict(
                        code=C.C_VISIT_WINDOW_IMPOSSIBLE,
                        message=(
                            f"{activity.node_id} 的当前固定游览尚未发生的部分 "
                            f"[{future_from}, {activity.estimated_leave_sod}) 无法落在任何开放窗口内；"
                            "超出闭馆的未来游览不能算作合法连续游览"
                        ),
                        node_id=activity.node_id,
                        expected=activity.estimated_leave_sod,
                        actual=tuple((window.start_sod, window.end_sod) for window in node.open_windows),
                    )
                )
        fixed_segments.append(
            Segment(
                SEG_FIXED_ACTIVITY,
                activity.visit_start_sod,
                activity.estimated_leave_sod,
                node_id=activity.node_id,
                label="仍在游览（预计离开是预测，不是实际完成）",
                is_prediction=True,
            )
        )
        deviations.append(
            Deviation(
                code=C.D_CURRENT_ACTIVITY_UNCONFIRMED,
                message=(
                    f"{activity.node_id} 仍在游览：其必去要求按固定完整游览计入未来计划，但实际状态仍未完成"
                ),
                node_id=activity.node_id,
            )
        )

    # ---- 路段齐备 ----
    steps, gap_nodes = _build_steps(start_node, planned_order, destination_id)
    for kind, first, second in steps:
        if kind != "drive":
            continue
        if (first, second) not in legs:
            conflicts.append(
                Conflict(
                    code=C.C_MISSING_TRANSPORT,
                    message=f"缺少有向路段 {first} -> {second}，不能按 0 秒、反向耗时或直线距离代替",
                    from_node_id=first,
                    to_node_id=second,
                )
            )

    # ---- 固定休息：剩余模式过滤已完成；已完全过去的报冲突并要求新条件 ----
    future_rests: list[Interval] = []
    for rest in sorted(_as_tuple(request.rest_intervals), key=lambda r: (r.start_sod, r.end_sod)):
        if mode == MODE_REMAINING and execution is not None:
            if any(done.start_sod == rest.start_sod and done.end_sod == rest.end_sod for done in execution.rests_done):
                deviations.append(
                    Deviation(
                        code=C.D_REST_ALREADY_DONE,
                        message=f"休息 [{rest.start_sod}, {rest.end_sod}) 已完成，不再重复安排",
                        seconds=rest.end_sod - rest.start_sod,
                    )
                )
                continue
        if rest.end_sod <= start_sod:
            conflicts.append(
                Conflict(
                    code=C.C_REST_WINDOW_IN_PAST,
                    message=(
                        f"固定休息 [{rest.start_sod}, {rest.end_sod}) 已完全过去，当前起算时刻为 {start_sod}，"
                        "需确认新的休息条件"
                    ),
                    expected=rest.end_sod,
                    actual=start_sod,
                    detail=rest.label or None,
                )
            )
            continue
        future_rests.append(rest)

    if mode == MODE_REMAINING and execution is not None:
        for missed in execution.rests_missed:
            deviations.append(
                Deviation(
                    code=C.D_REST_MISSED,
                    message=f"历史偏差：休息 [{missed.start_sod}, {missed.end_sod}) 已被错过，保留不消除",
                    seconds=max(0, missed.end_sod - missed.start_sod),
                    detail=missed.label or None,
                )
            )

    # ---- 时间线 ----
    timeline: _Timeline | None = None
    timeline_failed = False
    if not any(conflict.code in TIMELINE_BLOCKING_CODES for conflict in conflicts):
        baseline = _simulate(
            steps=steps,
            gap_nodes=gap_nodes,
            start_sod=start_sod,
            origin_id=destination_id,
            nodes=nodes,
            legs=legs,
            rests_by_gap={},
        )
        if baseline.failure is not None:
            conflicts.append(baseline.failure)
            timeline = baseline
            timeline_failed = True
        else:
            candidate_lists: list[list[int]] = []
            placement_blocked = False
            for rest in future_rests:
                candidates = [
                    gap
                    for gap in range(len(gap_nodes))
                    if nodes[gap_nodes[gap]].rest_allowed and baseline.gap_arrive[gap] <= rest.start_sod
                ]
                if not candidates:
                    conflicts.append(
                        Conflict(
                            code=C.C_REST_PLACEMENT_IMPOSSIBLE,
                            message=(
                                f"固定休息 [{rest.start_sod}, {rest.end_sod}) 无法安排在允许休息的节点："
                                "按最早时间线，该顺序中任何允许休息的节点都在休息开始之后才到达，"
                                "或该顺序中不存在允许休息的节点"
                            ),
                            expected=rest.start_sod,
                            actual=tuple(baseline.gap_arrive),
                            detail=tuple(gap_nodes),
                        )
                    )
                    placement_blocked = True
                    continue
                candidate_lists.append(candidates)

            if placement_blocked:
                timeline = baseline
                timeline_failed = True
            else:
                assignments = _nondecreasing_assignments(candidate_lists, REST_SEARCH_LIMIT)
                if assignments is None:
                    conflicts.append(
                        Conflict(
                            code=C.E_REST_SEARCH_LIMIT,
                            message=f"固定休息指派组合数超过上限 {REST_SEARCH_LIMIT}，未做贪心降级",
                            detail=len(future_rests),
                        )
                    )
                    timeline = baseline
                    timeline_failed = True
                else:
                    best: _Timeline | None = None
                    best_key: tuple | None = None
                    last_failure: Conflict | None = None
                    for assignment in assignments:
                        simulated = _simulate(
                            steps=steps,
                            gap_nodes=gap_nodes,
                            start_sod=start_sod,
                            origin_id=destination_id,
                            nodes=nodes,
                            legs=legs,
                            rests_by_gap=_group_rests(future_rests, assignment),
                        )
                        if simulated.failure is not None:
                            last_failure = simulated.failure
                            continue
                        key = (simulated.finish_sod, assignment)
                        if best_key is None or key < best_key:
                            best, best_key = simulated, key
                    if best is None:
                        conflicts.append(
                            last_failure
                            if last_failure is not None
                            else Conflict(
                                code=C.C_REST_PLACEMENT_IMPOSSIBLE,
                                message="在允许节点上找不到能完整覆盖全部固定休息的可行安排",
                                detail=len(future_rests),
                            )
                        )
                        timeline = baseline
                        timeline_failed = True
                    else:
                        timeline = best

    # 当前活动自身无法在开放窗口内完成，同样视为时间轴不可行。
    if any(conflict.code == C.C_VISIT_WINDOW_IMPOSSIBLE for conflict in conflicts):
        timeline_failed = True

    timeline_feasible = timeline is not None and not timeline_failed

    # ---- 截止时刻 ----
    finish_sod = timeline.finish_sod if (timeline_feasible and timeline is not None) else None
    deadline_overrun: int | None = None
    if finish_sod is not None and finish_sod > deadline_sod:
        deadline_overrun = finish_sod - deadline_sod
        conflicts.append(
            Conflict(
                code=C.C_DEADLINE_EXCEEDED,
                message=f"日程结束时刻 {finish_sod} 超过截止时刻 {deadline_sod}",
                expected=deadline_sod,
                actual=finish_sod,
                detail=deadline_overrun,
            )
        )

    # ---- 必去 ----
    must_visit_satisfied: list[str] = []
    must_visit_unmet: list[str] = []
    for node_id in _as_tuple(request.must_visit_ids):
        if node_id in planned_ids:
            must_visit_satisfied.append(node_id)
        elif mode == MODE_REMAINING and node_id in completed_ids:
            must_visit_satisfied.append(node_id)
        else:
            must_visit_unmet.append(node_id)
            if mode == MODE_REMAINING:
                extra = "；该景点已确认中途离开，不能自动取消必去要求" if node_id in left_early_ids else ""
                conflicts.append(
                    Conflict(
                        code=C.C_MUST_VISIT_UNMET,
                        message=f"必去景点 {node_id} 既不在待执行顺序、也未确认完成，必去要求未满足{extra}",
                        node_id=node_id,
                    )
                )
            else:
                conflicts.append(
                    Conflict(
                        code=C.C_MUST_VISIT_NOT_IN_ORDER,
                        message=f"必去景点 {node_id} 不在选定顺序中，必去要求未满足",
                        node_id=node_id,
                    )
                )

    # ---- 预约 ----
    confirmed_reservations = set(_as_tuple(request.confirmed_reservation_ids))
    for node_id in planned_ids:
        node = nodes[node_id]
        if node.requires_reservation and node_id not in confirmed_reservations:
            conflicts.append(
                Conflict(
                    code=C.C_RESERVATION_NOT_CONFIRMED,
                    message=f"{node_id} 要求预约且用户尚未确认预约，包含它的路线不能正式通过",
                    node_id=node_id,
                )
            )

    # ---- 门票与预算 ----
    ticket_lines: list[TicketLine] = []
    paid_total: int | None = 0
    for node_id in sorted(payments):
        payment = payments[node_id]
        status = _status(payment.amount.status)
        if status == "known":
            paid_total += payment.amount.cents
            ticket_lines.append(TicketLine(node_id, "paid", payment.amount.cents))
        else:
            paid_total = None
            conflicts.append(
                Conflict(
                    code=C.C_PAYMENT_AMOUNT_UNKNOWN,
                    message=f"{node_id} 的已付金额未知，不能按 0 计入累计门票费用",
                    node_id=node_id,
                    detail=status,
                )
            )

    future_due_total: int | None = 0
    for node_id in planned_ids:
        if node_id in payments:
            continue
        node = nodes[node_id]
        status = _status(node.ticket.status)
        if status != "known":
            future_due_total = None
            continue
        future_due_total += node.ticket.cents
        ticket_lines.append(TicketLine(node_id, "standard", node.ticket.cents))

    cumulative: int | None
    if paid_total is None or future_due_total is None:
        cumulative = None
    else:
        cumulative = paid_total + future_due_total

    budget_overrun: int | None = None
    if cumulative is not None and cumulative > budget_cents:
        budget_overrun = cumulative - budget_cents
        conflicts.append(
            Conflict(
                code=C.C_BUDGET_EXCEEDED,
                message=f"累计门票费用 {cumulative} 分超过单人门票预算 {budget_cents} 分",
                expected=budget_cents,
                actual=cumulative,
                detail=budget_overrun,
            )
        )
    budget_passed = cumulative is not None and cumulative <= budget_cents

    # ---- 兴趣分 ----
    interest_tags = set(_as_tuple(request.interest_tags))
    interest_lines: list[InterestLine] = []
    for node_id in planned_ids:
        matched = tuple(sorted(set(nodes[node_id].tags) & interest_tags))
        interest_lines.append(InterestLine(node_id, matched, len(matched)))
    interest_score = sum(line.score for line in interest_lines)

    # ---- 仅返程 ----
    return_only = mode == MODE_REMAINING and not planned_order
    return_only_eligible = (
        return_only
        and len(completed_ids) >= 1
        and (execution is None or execution.current_activity is None)
        and not must_visit_unmet
        and timeline_feasible
        and budget_passed
    )
    if return_only and not return_only_eligible:
        reasons = []
        if len(completed_ids) < 1:
            reasons.append("尚无已确认完成游览的景点")
        if execution is not None and execution.current_activity is not None:
            reasons.append("仍有进行中的当前活动")
        if must_visit_unmet:
            reasons.append("仍有未完成的必去要求")
        if not timeline_feasible:
            reasons.append("时间轴不可行")
        if not budget_passed:
            reasons.append("累计预算未通过")
        deviations.append(
            Deviation(
                code=C.D_RETURN_ONLY_NOT_ELIGIBLE,
                message="仅返程预览不满足正式条件：" + "；".join(reasons),
                detail=tuple(reasons),
            )
        )

    # ---- 汇总判定 ----
    fully_calculable = not any(conflict.code in DATA_GAP_CONFLICT_CODES for conflict in conflicts)
    blocking = [conflict for conflict in conflicts if conflict.code in BLOCKING_CONFLICT_CODES]
    future_hard_constraints_passed = timeline_feasible and not blocking
    formally_passed = fully_calculable and future_hard_constraints_passed and budget_passed

    segments = list(fixed_segments)
    if timeline is not None:
        segments.extend(timeline.segments)

    # 时间轴不可行时，除 segments（诊断用）以外的时间汇总一律返回 None：
    # 那些数值来自未完成休息安排的部分时间线，不能当作本次请求的完整时间线汇总。
    summary_available = timeline is not None and timeline_feasible

    return CalcResult(
        request_id=request.request_id,
        mode=mode,
        dataset_note=DATASET_NOTE,
        fully_calculable=fully_calculable,
        timeline_feasible=timeline_feasible,
        future_hard_constraints_passed=future_hard_constraints_passed,
        budget_passed=budget_passed,
        formally_passed=formally_passed,
        return_only=return_only,
        return_only_eligible=return_only_eligible,
        segments=tuple(segments),
        timeline_start_sod=timeline_start_sod,
        return_sod=timeline.return_sod if summary_available else None,
        finish_sod=finish_sod,
        total_drive_seconds=timeline.total_drive_seconds if summary_available else None,
        total_wait_seconds=timeline.total_wait_seconds if summary_available else None,
        total_visit_seconds=timeline.total_visit_seconds if summary_available else None,
        total_rest_seconds=timeline.total_rest_seconds if summary_available else None,
        planned_node_ids=tuple(planned_ids),
        must_visit_satisfied_ids=tuple(must_visit_satisfied),
        must_visit_unmet_ids=tuple(must_visit_unmet),
        interest_score=interest_score,
        interest_lines=tuple(interest_lines),
        ticket_lines=tuple(ticket_lines),
        paid_total_cents=paid_total,
        future_due_total_cents=future_due_total,
        cumulative_ticket_cents=cumulative,
        budget_cents=budget_cents,
        budget_overrun_cents=budget_overrun,
        deadline_sod=deadline_sod,
        deadline_overrun_seconds=deadline_overrun,
        hard_violation_count=len(conflicts),
        conflicts=tuple(conflicts),
        deviations=tuple(deviations),
        errors=(),
    )
