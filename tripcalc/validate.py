"""输入校验：只产出结构化错误，不做业务核算、不修改调用方对象。

对预期内的输入问题一律返回错误列表，不抛异常；只有传入对象本身类型错误时由调用方处理。
"""

from __future__ import annotations

import datetime

from . import codes as C
from .model import (
    MODE_INITIAL,
    MODE_REMAINING,
    KIND_ORIGIN,
    KIND_ATTRACTION,
    RESULT_COMPLETED,
    RESULT_LEFT_EARLY,
    SOD_MAX,
    SOD_MIN,
    CalcRequest,
    Conflict,
    CurrentActivity,
    Duration,
    ExecutionSnapshot,
    HistoryDeviation,
    Interval,
    LegSnapshot,
    Money,
    NodeSnapshot,
    Payment,
    VisitRecord,
    ValueStatus,
)

VALID_STATUSES = ("known", "unknown", "not_applicable")
VALID_MODES = (MODE_INITIAL, MODE_REMAINING)
VALID_KINDS = (KIND_ORIGIN, KIND_ATTRACTION)
VALID_RESULTS = (RESULT_COMPLETED, RESULT_LEFT_EARLY)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_id(value: object) -> bool:
    """任何集合/字典查找之前必须先过这一关：ID 必须是非空字符串。

    列表、字典等不可哈希对象在 `in` 或索引时会抛 TypeError，因此不能直接用于查找。
    """

    return isinstance(value, str) and value != ""


def _check_id(value: object, field_name: str, errors: list[Conflict]) -> bool:
    if _is_valid_id(value):
        return True
    _err(
        errors,
        C.E_INVALID_ID,
        f"{field_name} 必须是非空字符串 ID，实际 {value!r}",
        detail=field_name,
    )
    return False


def _err(errors: list[Conflict], code: str, message: str, **kwargs: object) -> None:
    errors.append(Conflict(code=code, message=message, **kwargs))


def _as_tuple(value: object) -> tuple | None:
    if isinstance(value, tuple):
        return value
    if isinstance(value, list):
        return tuple(value)
    return None


def _status_of(value: object) -> str | None:
    if isinstance(value, ValueStatus):
        return value.value
    if isinstance(value, str):
        return value
    return None


def _check_money(value: object, field_name: str, errors: list[Conflict]) -> None:
    if not isinstance(value, Money):
        _err(errors, C.E_TYPE_ERROR, f"{field_name} 必须是 Money", detail=field_name)
        return
    status = _status_of(value.status)
    if status not in VALID_STATUSES:
        _err(errors, C.E_VALUE_STATUS_INCONSISTENT, f"{field_name}.status 非法：{value.status!r}", detail=field_name)
        return
    if status == "known":
        if not _is_int(value.cents) or value.cents < 0:
            _err(
                errors,
                C.E_VALUE_STATUS_INCONSISTENT,
                f"{field_name} 为 known 时 cents 必须是 >= 0 的整数分，实际 {value.cents!r}",
                detail=field_name,
            )
    elif value.cents is not None:
        _err(
            errors,
            C.E_VALUE_STATUS_INCONSISTENT,
            f"{field_name} 非 known 时 cents 必须为 None，实际 {value.cents!r}",
            detail=field_name,
        )


def _check_duration(value: object, field_name: str, errors: list[Conflict]) -> None:
    if not isinstance(value, Duration):
        _err(errors, C.E_TYPE_ERROR, f"{field_name} 必须是 Duration", detail=field_name)
        return
    status = _status_of(value.status)
    if status not in VALID_STATUSES:
        _err(errors, C.E_VALUE_STATUS_INCONSISTENT, f"{field_name}.status 非法：{value.status!r}", detail=field_name)
        return
    if status == "known":
        if not _is_int(value.seconds) or value.seconds <= 0:
            _err(
                errors,
                C.E_VALUE_STATUS_INCONSISTENT,
                f"{field_name} 为 known 时 seconds 必须是 > 0 的整数秒，实际 {value.seconds!r}",
                detail=field_name,
            )
    elif value.seconds is not None:
        _err(
            errors,
            C.E_VALUE_STATUS_INCONSISTENT,
            f"{field_name} 非 known 时 seconds 必须为 None，实际 {value.seconds!r}",
            detail=field_name,
        )


def _check_interval(value: object, field_name: str, errors: list[Conflict], invalid_code: str) -> None:
    if not isinstance(value, Interval):
        _err(errors, C.E_TYPE_ERROR, f"{field_name} 必须是 Interval", detail=field_name)
        return
    if not _is_int(value.start_sod) or not _is_int(value.end_sod):
        _err(errors, C.E_TYPE_ERROR, f"{field_name} 的 start_sod/end_sod 必须是整数秒", detail=field_name)
        return
    if not (SOD_MIN <= value.start_sod < SOD_MAX) or not (SOD_MIN < value.end_sod <= SOD_MAX):
        _err(
            errors,
            C.E_SOD_OUT_OF_RANGE,
            f"{field_name} 时刻超出 [0, 86400)，实际 [{value.start_sod}, {value.end_sod})",
            detail=field_name,
        )
        return
    if value.start_sod >= value.end_sod:
        _err(
            errors,
            invalid_code,
            f"{field_name} 必须是半开区间且 start < end，实际 [{value.start_sod}, {value.end_sod})",
            detail=field_name,
        )


def _validate_scalars(request: CalcRequest, errors: list[Conflict]) -> None:
    if not isinstance(request.request_id, str) or not request.request_id:
        _err(errors, C.E_EMPTY_REQUEST_ID, "request_id 必须是非空字符串", detail="request_id")

    mode = request.mode.value if hasattr(request.mode, "value") else request.mode
    if mode not in VALID_MODES:
        _err(errors, C.E_MODE_INVALID, f"mode 必须是 {VALID_MODES} 之一，实际 {request.mode!r}", detail="mode")

    if isinstance(request.date, str):
        try:
            datetime.date.fromisoformat(request.date)
        except ValueError:
            _err(errors, C.E_INVALID_DATE, f"date 必须是 ISO 日期（YYYY-MM-DD），实际 {request.date!r}", detail="date")
    else:
        _err(errors, C.E_TYPE_ERROR, "date 必须是字符串", detail="date")

    for name, value in (("depart_sod", request.depart_sod), ("deadline_sod", request.deadline_sod)):
        if not _is_int(value):
            _err(errors, C.E_TYPE_ERROR, f"{name} 必须是整数秒", detail=name)
        elif not (SOD_MIN <= value < SOD_MAX):
            _err(errors, C.E_SOD_OUT_OF_RANGE, f"{name} 超出 [0, 86400)，实际 {value}", detail=name)

    if _is_int(request.depart_sod) and _is_int(request.deadline_sod) and request.depart_sod > request.deadline_sod:
        _err(
            errors,
            C.E_INVALID_TIME_RANGE,
            f"depart_sod 不得晚于 deadline_sod，实际 {request.depart_sod} > {request.deadline_sod}",
            detail="depart_sod/deadline_sod",
        )

    if not _is_int(request.budget_cents):
        _err(errors, C.E_TYPE_ERROR, "budget_cents 必须是整数分", detail="budget_cents")
    elif request.budget_cents < 0:
        _err(errors, C.E_NEGATIVE_VALUE, f"budget_cents 不得为负，实际 {request.budget_cents}", detail="budget_cents")


def _validate_nodes(request: CalcRequest, errors: list[Conflict]) -> dict[str, NodeSnapshot]:
    raw = _as_tuple(request.nodes)
    if raw is None:
        _err(errors, C.E_TYPE_ERROR, "nodes 必须是元组或列表", detail="nodes")
        return {}
    if not raw:
        _err(errors, C.E_TYPE_ERROR, "nodes 不得为空", detail="nodes")
        return {}

    by_id: dict[str, NodeSnapshot] = {}
    for index, node in enumerate(raw):
        field_name = f"nodes[{index}]"
        if not isinstance(node, NodeSnapshot):
            _err(errors, C.E_TYPE_ERROR, f"{field_name} 必须是 NodeSnapshot", detail=field_name)
            continue
        if not _check_id(node.node_id, f"{field_name}.node_id", errors):
            continue
        if node.node_id in by_id:
            _err(errors, C.E_DUPLICATE_NODE_ID, f"node_id 重复：{node.node_id}", node_id=node.node_id)
            continue
        by_id[node.node_id] = node

        kind = node.kind.value if hasattr(node.kind, "value") else node.kind
        if kind not in VALID_KINDS:
            _err(errors, C.E_NODE_KIND_INVALID, f"{node.node_id} 的 kind 非法：{node.kind!r}", node_id=node.node_id)
        if not isinstance(node.name, str):
            _err(errors, C.E_TYPE_ERROR, f"{node.node_id}.name 必须是字符串", node_id=node.node_id)
        if not isinstance(node.enabled, bool):
            _err(errors, C.E_TYPE_ERROR, f"{node.node_id}.enabled 必须是布尔", node_id=node.node_id)
        if not isinstance(node.requires_reservation, bool):
            _err(errors, C.E_TYPE_ERROR, f"{node.node_id}.requires_reservation 必须是布尔", node_id=node.node_id)
        if not isinstance(node.rest_allowed, bool):
            _err(errors, C.E_TYPE_ERROR, f"{node.node_id}.rest_allowed 必须是布尔", node_id=node.node_id)

        tags = _as_tuple(node.tags)
        if tags is None or any(not isinstance(tag, str) for tag in tags):
            _err(errors, C.E_TYPE_ERROR, f"{node.node_id}.tags 必须是字符串元组", node_id=node.node_id)

        _check_money(node.ticket, f"{node.node_id}.ticket", errors)
        _check_duration(node.visit_duration, f"{node.node_id}.visit_duration", errors)

        windows = _as_tuple(node.open_windows)
        if windows is None:
            _err(errors, C.E_TYPE_ERROR, f"{node.node_id}.open_windows 必须是元组或列表", node_id=node.node_id)
            windows = ()
        window_status = _status_of(node.open_windows_status)
        if window_status not in VALID_STATUSES:
            _err(
                errors,
                C.E_VALUE_STATUS_INCONSISTENT,
                f"{node.node_id}.open_windows_status 非法：{node.open_windows_status!r}",
                node_id=node.node_id,
            )
        for w_index, window in enumerate(windows):
            _check_interval(window, f"{node.node_id}.open_windows[{w_index}]", errors, C.E_OPEN_WINDOW_INVALID)
        if window_status == "known" and not windows:
            _err(
                errors,
                C.E_OPEN_WINDOW_INVALID,
                f"{node.node_id} 的 open_windows_status 为 known 但没有任何开放窗口",
                node_id=node.node_id,
            )
        if window_status in ("unknown", "not_applicable") and windows:
            _err(
                errors,
                C.E_VALUE_STATUS_INCONSISTENT,
                f"{node.node_id} 的 open_windows_status 为 {window_status} 但给出了开放窗口",
                node_id=node.node_id,
            )
        ordered_windows = sorted(
            (w for w in windows if isinstance(w, Interval)),
            key=lambda w: (w.start_sod, w.end_sod),
        )
        for prev, cur in zip(ordered_windows, ordered_windows[1:]):
            if cur.start_sod < prev.end_sod:
                _err(
                    errors,
                    C.E_OPEN_WINDOW_INVALID,
                    f"{node.node_id} 的开放窗口重叠：[{prev.start_sod}, {prev.end_sod}) 与 [{cur.start_sod}, {cur.end_sod})",
                    node_id=node.node_id,
                )

        if node.last_entry_sod is not None:
            if not _is_int(node.last_entry_sod) or not (SOD_MIN <= node.last_entry_sod < SOD_MAX):
                _err(
                    errors,
                    C.E_SOD_OUT_OF_RANGE,
                    f"{node.node_id}.last_entry_sod 必须是 [0, 86400) 的整数秒",
                    node_id=node.node_id,
                )
        if node.entry_window is not None:
            _check_interval(node.entry_window, f"{node.node_id}.entry_window", errors, C.E_ENTRY_WINDOW_INVALID)

    return by_id


def _validate_legs(request: CalcRequest, errors: list[Conflict], nodes: dict[str, NodeSnapshot]) -> None:
    raw = _as_tuple(request.legs)
    if raw is None:
        _err(errors, C.E_TYPE_ERROR, "legs 必须是元组或列表", detail="legs")
        return
    seen: set[tuple[str, str]] = set()
    for index, leg in enumerate(raw):
        field_name = f"legs[{index}]"
        if not isinstance(leg, LegSnapshot):
            _err(errors, C.E_TYPE_ERROR, f"{field_name} 必须是 LegSnapshot", detail=field_name)
            continue
        from_ok = _check_id(leg.from_node_id, f"{field_name}.from_node_id", errors)
        to_ok = _check_id(leg.to_node_id, f"{field_name}.to_node_id", errors)
        if not (from_ok and to_ok):
            continue
        if leg.from_node_id not in nodes:
            _err(errors, C.E_UNKNOWN_NODE_ID, f"{field_name} 的起点不存在：{leg.from_node_id!r}", detail=field_name)
        if leg.to_node_id not in nodes:
            _err(errors, C.E_UNKNOWN_NODE_ID, f"{field_name} 的终点不存在：{leg.to_node_id!r}", detail=field_name)
        if leg.from_node_id == leg.to_node_id:
            _err(errors, C.E_SELF_LOOP_LEG, f"路段不得自环：{leg.from_node_id}", node_id=leg.from_node_id)
        key = (leg.from_node_id, leg.to_node_id)
        if key in seen:
            _err(
                errors,
                C.E_DUPLICATE_LEG,
                f"有向路段重复：{key[0]} -> {key[1]}",
                from_node_id=key[0],
                to_node_id=key[1],
            )
        seen.add(key)
        if not _is_int(leg.seconds) or leg.seconds <= 0:
            _err(
                errors,
                C.E_LEG_NONPOSITIVE,
                f"{key[0]} -> {key[1]} 的耗时必须是 > 0 的整数秒，实际 {leg.seconds!r}",
                from_node_id=key[0],
                to_node_id=key[1],
            )


def _validate_lists(request: CalcRequest, errors: list[Conflict], nodes: dict[str, NodeSnapshot]) -> None:
    candidates = _as_tuple(request.candidate_ids)
    if candidates is None:
        _err(errors, C.E_TYPE_ERROR, "candidate_ids 必须是元组或列表", detail="candidate_ids")
        candidates = ()
    candidate_set: set[str] = set()
    for index, node_id in enumerate(candidates):
        if not _check_id(node_id, f"candidate_ids[{index}]", errors):
            continue
        if node_id not in nodes:
            _err(errors, C.E_UNKNOWN_NODE_ID, f"候选清单包含不存在的节点：{node_id!r}", node_id=node_id)
            continue
        if node_id in candidate_set:
            _err(errors, C.E_DUPLICATE_NODE_ID, f"候选清单重复：{node_id}", node_id=node_id)
        candidate_set.add(node_id)
        if nodes[node_id].kind != KIND_ATTRACTION:
            _err(
                errors,
                C.E_CANDIDATE_NOT_ATTRACTION,
                f"候选清单只能包含景点，{node_id} 的 kind 为 {nodes[node_id].kind!r}",
                node_id=node_id,
            )

    must_visit = _as_tuple(request.must_visit_ids)
    if must_visit is None:
        _err(errors, C.E_TYPE_ERROR, "must_visit_ids 必须是元组或列表", detail="must_visit_ids")
        must_visit = ()
    seen_must: set[str] = set()
    for index, node_id in enumerate(must_visit):
        if not _check_id(node_id, f"must_visit_ids[{index}]", errors):
            continue
        if node_id in seen_must:
            _err(errors, C.E_DUPLICATE_MUST_VISIT, f"必去清单重复：{node_id}", node_id=node_id)
        seen_must.add(node_id)
        if node_id not in candidate_set:
            _err(
                errors,
                C.E_MUST_VISIT_NOT_IN_CANDIDATES,
                f"必去景点 {node_id!r} 不在候选清单中",
                node_id=node_id,
            )

    order = _as_tuple(request.order)
    if order is None:
        _err(errors, C.E_TYPE_ERROR, "order 必须是元组或列表", detail="order")
        order = ()
    seen_order: set[str] = set()
    for index, node_id in enumerate(order):
        if not _check_id(node_id, f"order[{index}]", errors):
            continue
        if node_id not in nodes:
            _err(errors, C.E_UNKNOWN_NODE_ID, f"顺序包含不存在的节点：{node_id!r}", node_id=node_id)
            continue
        if node_id in seen_order:
            _err(errors, C.E_DUPLICATE_ORDER_ID, f"顺序中节点重复：{node_id}", node_id=node_id)
        seen_order.add(node_id)
        if nodes[node_id].kind != KIND_ATTRACTION:
            _err(
                errors,
                C.E_ORDER_NOT_ATTRACTION,
                f"顺序只能包含景点，{node_id} 的 kind 为 {nodes[node_id].kind!r}",
                node_id=node_id,
            )
        if node_id not in candidate_set:
            _err(
                errors,
                C.E_ORDER_NOT_IN_CANDIDATES,
                f"顺序中的 {node_id} 不在候选清单中",
                node_id=node_id,
            )
        if not nodes[node_id].enabled:
            _err(errors, C.E_NODE_DISABLED, f"顺序中的 {node_id} 已停用", node_id=node_id)

    interests = _as_tuple(request.interest_tags)
    if interests is None or any(not isinstance(tag, str) for tag in interests):
        _err(errors, C.E_TYPE_ERROR, "interest_tags 必须是字符串元组", detail="interest_tags")

    reservations = _as_tuple(request.confirmed_reservation_ids)
    if reservations is None:
        _err(errors, C.E_TYPE_ERROR, "confirmed_reservation_ids 必须是元组或列表", detail="confirmed_reservation_ids")
    else:
        for index, node_id in enumerate(reservations):
            if not _check_id(node_id, f"confirmed_reservation_ids[{index}]", errors):
                continue
            if node_id not in nodes:
                _err(
                    errors,
                    C.E_UNKNOWN_NODE_ID,
                    f"预约确认清单包含不存在的节点：{node_id!r}",
                    node_id=node_id,
                )


def _validate_rests(request: CalcRequest, errors: list[Conflict]) -> None:
    raw = _as_tuple(request.rest_intervals)
    if raw is None:
        _err(errors, C.E_TYPE_ERROR, "rest_intervals 必须是元组或列表", detail="rest_intervals")
        return
    intervals: list[Interval] = []
    for index, interval in enumerate(raw):
        field_name = f"rest_intervals[{index}]"
        if not isinstance(interval, Interval):
            _err(errors, C.E_TYPE_ERROR, f"{field_name} 必须是 Interval", detail=field_name)
            continue
        if not _is_int(interval.start_sod) or not _is_int(interval.end_sod):
            _err(errors, C.E_TYPE_ERROR, f"{field_name} 的 start_sod/end_sod 必须是整数秒", detail=field_name)
            continue
        if not (SOD_MIN <= interval.start_sod < SOD_MAX) or not (SOD_MIN < interval.end_sod <= SOD_MAX):
            _err(
                errors,
                C.E_SOD_OUT_OF_RANGE,
                f"{field_name} 开始须在 [0, 86400)、结束须在 (0, 86400]，实际 [{interval.start_sod}, {interval.end_sod})",
                detail=field_name,
            )
            continue
        if interval.start_sod >= interval.end_sod:
            _err(
                errors,
                C.E_REST_INTERVAL_INVALID,
                f"{field_name} 必须满足 start < end，实际 [{interval.start_sod}, {interval.end_sod})",
                detail=field_name,
            )
            continue
        intervals.append(interval)

    ordered = sorted(intervals, key=lambda i: (i.start_sod, i.end_sod))
    for prev, cur in zip(ordered, ordered[1:]):
        if cur.start_sod < prev.end_sod:
            _err(
                errors,
                C.E_REST_INTERVAL_OVERLAP,
                f"固定休息区间重叠或重复：[{prev.start_sod}, {prev.end_sod}) 与 [{cur.start_sod}, {cur.end_sod})",
                detail="rest_intervals",
            )


def _check_rest_facts(
    raw, field_name: str, errors: list[Conflict], current_sod, overlap_code: str
) -> list[Interval]:
    """校验休息事实集合：当日合法半开区间、必须是已经结束的事实、集合内部不重叠。"""

    intervals: list[Interval] = []
    for index, interval in enumerate(raw):
        item = f"{field_name}[{index}]"
        if not isinstance(interval, Interval):
            _err(errors, C.E_TYPE_ERROR, f"{item} 必须是 Interval", detail=item)
            continue
        if not _is_int(interval.start_sod) or not _is_int(interval.end_sod):
            _err(errors, C.E_TYPE_ERROR, f"{item} 的 start_sod/end_sod 必须是整数秒", detail=item)
            continue
        if not (SOD_MIN <= interval.start_sod < SOD_MAX) or not (SOD_MIN < interval.end_sod <= SOD_MAX):
            _err(
                errors,
                C.E_SOD_OUT_OF_RANGE,
                f"{item} 时刻超出 [0, 86400)，实际 [{interval.start_sod}, {interval.end_sod})",
                detail=item,
            )
            continue
        if interval.start_sod >= interval.end_sod:
            _err(
                errors,
                C.E_REST_INTERVAL_INVALID,
                f"{item} 必须满足 start < end，实际 [{interval.start_sod}, {interval.end_sod})",
                detail=item,
            )
            continue
        if _is_int(current_sod) and interval.end_sod > current_sod:
            _err(
                errors,
                C.E_REST_FACT_AFTER_CURRENT,
                f"{item} 的结束时刻 {interval.end_sod} 晚于当前时刻 {current_sod}；"
                "已完成或已错过都必须是已经结束的事实，不能提前登记",
                expected=current_sod,
                actual=interval.end_sod,
                detail=item,
            )
            continue
        intervals.append(interval)

    ordered = sorted(intervals, key=lambda i: (i.start_sod, i.end_sod))
    for prev, cur in zip(ordered, ordered[1:]):
        if cur.start_sod < prev.end_sod:
            _err(
                errors,
                overlap_code,
                f"{field_name} 内部区间重叠或重复："
                f"[{prev.start_sod}, {prev.end_sod}) 与 [{cur.start_sod}, {cur.end_sod})",
                detail=field_name,
            )
    return intervals


def _validate_execution(request: CalcRequest, errors: list[Conflict], nodes: dict[str, NodeSnapshot]) -> None:
    mode = request.mode.value if hasattr(request.mode, "value") else request.mode
    execution = request.execution
    if mode == MODE_INITIAL:
        if execution is not None:
            _err(
                errors,
                C.E_EXECUTION_NOT_ALLOWED,
                "initial 模式不得提供执行事实（execution）",
                detail="execution",
            )
        return
    if mode != MODE_REMAINING:
        return
    if execution is None:
        _err(errors, C.E_EXECUTION_REQUIRED, "remaining 模式必须提供执行事实（execution）", detail="execution")
        return
    if not isinstance(execution, ExecutionSnapshot):
        _err(errors, C.E_TYPE_ERROR, "execution 必须是 ExecutionSnapshot", detail="execution")
        return

    if not _is_int(execution.current_sod) or not (SOD_MIN <= execution.current_sod < SOD_MAX):
        _err(
            errors,
            C.E_SOD_OUT_OF_RANGE,
            f"current_sod 必须是 [0, 86400) 的整数秒，实际 {execution.current_sod!r}",
            detail="current_sod",
        )
    location_ok = _check_id(execution.current_location_id, "current_location_id", errors)
    if location_ok and execution.current_location_id not in nodes:
        _err(
            errors,
            C.E_CURRENT_LOCATION_UNKNOWN,
            f"当前地点不存在：{execution.current_location_id!r}",
            detail="current_location_id",
        )

    visits = _as_tuple(execution.visits)
    if visits is None:
        _err(errors, C.E_TYPE_ERROR, "execution.visits 必须是元组或列表", detail="visits")
        visits = ()
    seen_visit: set[str] = set()
    for index, record in enumerate(visits):
        field_name = f"execution.visits[{index}]"
        if not isinstance(record, VisitRecord):
            _err(errors, C.E_TYPE_ERROR, f"{field_name} 必须是 VisitRecord", detail=field_name)
            continue
        if not _check_id(record.node_id, f"{field_name}.node_id", errors):
            continue
        if record.node_id not in nodes:
            _err(errors, C.E_UNKNOWN_NODE_ID, f"{field_name} 引用了不存在的节点：{record.node_id!r}", node_id=record.node_id)
            continue
        if nodes[record.node_id].kind != KIND_ATTRACTION:
            _err(
                errors,
                C.E_VISIT_NODE_NOT_ATTRACTION,
                f"{field_name} 只能引用景点，{record.node_id} 的 kind 为 "
                f"{nodes[record.node_id].kind!r}；实际游览记录不能落在起点上",
                node_id=record.node_id,
            )
        if record.node_id in seen_visit:
            _err(
                errors,
                C.E_DUPLICATE_VISIT_RECORD,
                f"同一景点出现多条实际记录：{record.node_id}",
                node_id=record.node_id,
            )
        seen_visit.add(record.node_id)

        result = record.result.value if hasattr(record.result, "value") else record.result
        if result is not None and result not in VALID_RESULTS:
            _err(
                errors,
                C.E_VISIT_RESULT_INVALID,
                f"{record.node_id} 的游览结果非法：{record.result!r}",
                node_id=record.node_id,
            )

        times = {
            "arrive_sod": record.arrive_sod,
            "visit_start_sod": record.visit_start_sod,
            "leave_sod": record.leave_sod,
        }
        for name, value in times.items():
            if value is None:
                continue
            if not _is_int(value) or not (SOD_MIN <= value < SOD_MAX):
                _err(
                    errors,
                    C.E_SOD_OUT_OF_RANGE,
                    f"{record.node_id}.{name} 必须是 [0, 86400) 的整数秒，实际 {value!r}",
                    node_id=record.node_id,
                )
        ordered_times = [value for value in (record.arrive_sod, record.visit_start_sod, record.leave_sod) if _is_int(value)]
        if ordered_times != sorted(ordered_times):
            _err(
                errors,
                C.E_VISIT_TIMES_INCONSISTENT,
                f"{record.node_id} 的实际到达/开始/离开时刻不满足先到达后开始再离开",
                node_id=record.node_id,
                expected="arrive <= visit_start <= leave",
                actual=(record.arrive_sod, record.visit_start_sod, record.leave_sod),
            )
        if _is_int(execution.current_sod):
            for name, value in times.items():
                if _is_int(value) and value > execution.current_sod:
                    _err(
                        errors,
                        C.E_ACTUAL_TIME_AFTER_CURRENT,
                        f"{record.node_id} 的 {name}={value} 晚于当前时刻 {execution.current_sod}；"
                        "已发生的实际时刻不能落在未来",
                        node_id=record.node_id,
                        expected=execution.current_sod,
                        actual=value,
                    )

    payments = _as_tuple(execution.payments)
    if payments is None:
        _err(errors, C.E_TYPE_ERROR, "execution.payments 必须是元组或列表", detail="payments")
        payments = ()
    seen_payment: set[str] = set()
    for index, payment in enumerate(payments):
        field_name = f"execution.payments[{index}]"
        if not isinstance(payment, Payment):
            _err(errors, C.E_TYPE_ERROR, f"{field_name} 必须是 Payment", detail=field_name)
            continue
        if not _check_id(payment.node_id, f"{field_name}.node_id", errors):
            continue
        if payment.node_id not in nodes:
            _err(
                errors,
                C.E_PAYMENT_UNKNOWN_NODE,
                f"{field_name} 引用了不存在的节点：{payment.node_id!r}",
                node_id=payment.node_id,
            )
            continue
        if nodes[payment.node_id].kind != KIND_ATTRACTION:
            _err(
                errors,
                C.E_PAYMENT_NODE_NOT_ATTRACTION,
                f"{field_name} 只能引用景点，{payment.node_id} 的 kind 为 "
                f"{nodes[payment.node_id].kind!r}；付款只适用于景点门票",
                node_id=payment.node_id,
            )
        if payment.node_id in seen_payment:
            _err(errors, C.E_DUPLICATE_PAYMENT, f"同一景点出现多条已付记录：{payment.node_id}", node_id=payment.node_id)
        seen_payment.add(payment.node_id)
        _check_money(payment.amount, f"{field_name}.amount", errors)

    activity = execution.current_activity
    if activity is not None:
        if not isinstance(activity, CurrentActivity):
            _err(errors, C.E_TYPE_ERROR, "execution.current_activity 必须是 CurrentActivity", detail="current_activity")
        else:
            activity_id_ok = _check_id(activity.node_id, "current_activity.node_id", errors)
            if activity_id_ok and activity.node_id not in nodes:
                _err(
                    errors,
                    C.E_UNKNOWN_NODE_ID,
                    f"当前活动引用了不存在的节点：{activity.node_id!r}",
                    node_id=activity.node_id,
                )
            elif activity_id_ok and nodes[activity.node_id].kind != KIND_ATTRACTION:
                _err(
                    errors,
                    C.E_CURRENT_ACTIVITY_NOT_ATTRACTION,
                    f"当前活动只能指向景点，{activity.node_id} 的 kind 为 "
                    f"{nodes[activity.node_id].kind!r}；起点不能作为仍在游览的活动",
                    node_id=activity.node_id,
                )
            if activity_id_ok and activity.node_id in seen_visit:
                record = next((r for r in visits if isinstance(r, VisitRecord) and r.node_id == activity.node_id), None)
                if record is not None:
                    if record.result is not None:
                        _err(
                            errors,
                            C.E_CURRENT_ACTIVITY_ALREADY_RESULTED,
                            f"当前活动 {activity.node_id} 已有游览结果 {record.result!r}，不能同时仍在游览",
                            node_id=activity.node_id,
                        )
                    if record.leave_sod is not None:
                        _err(
                            errors,
                            C.E_CURRENT_ACTIVITY_HAS_LEAVE,
                            f"当前活动 {activity.node_id} 仍在游览，但实际记录已有离开时刻 "
                            f"{record.leave_sod}，不能同时保留",
                            node_id=activity.node_id,
                            expected=None,
                            actual=record.leave_sod,
                        )
                    if (
                        _is_int(record.visit_start_sod)
                        and _is_int(activity.visit_start_sod)
                        and record.visit_start_sod != activity.visit_start_sod
                    ):
                        _err(
                            errors,
                            C.E_CURRENT_ACTIVITY_START_MISMATCH,
                            f"当前活动 {activity.node_id} 的实际游览开始 {activity.visit_start_sod} "
                            f"与实际记录 {record.visit_start_sod} 不一致",
                            node_id=activity.node_id,
                            expected=activity.visit_start_sod,
                            actual=record.visit_start_sod,
                        )
                    if (
                        _is_int(record.arrive_sod)
                        and _is_int(activity.visit_start_sod)
                        and record.arrive_sod > activity.visit_start_sod
                    ):
                        _err(
                            errors,
                            C.E_CURRENT_ACTIVITY_START_MISMATCH,
                            f"当前活动 {activity.node_id} 的实际到达 {record.arrive_sod} "
                            f"晚于实际游览开始 {activity.visit_start_sod}",
                            node_id=activity.node_id,
                            expected=f"arrive <= {activity.visit_start_sod}",
                            actual=record.arrive_sod,
                        )
            for name, value in (
                ("visit_start_sod", activity.visit_start_sod),
                ("estimated_leave_sod", activity.estimated_leave_sod),
            ):
                if not _is_int(value) or not (SOD_MIN <= value < SOD_MAX):
                    _err(
                        errors,
                        C.E_SOD_OUT_OF_RANGE,
                        f"current_activity.{name} 必须是 [0, 86400) 的整数秒，实际 {value!r}",
                        node_id=activity.node_id,
                    )
            if _is_int(activity.visit_start_sod) and _is_int(activity.estimated_leave_sod):
                if activity.visit_start_sod > activity.estimated_leave_sod:
                    _err(
                        errors,
                        C.E_CURRENT_ACTIVITY_INCONSISTENT,
                        f"当前活动 {activity.node_id} 的预计离开早于实际游览开始",
                        node_id=activity.node_id,
                        expected="visit_start_sod <= estimated_leave_sod",
                        actual=(activity.visit_start_sod, activity.estimated_leave_sod),
                    )
                if _is_int(execution.current_sod) and not (
                    activity.visit_start_sod <= execution.current_sod <= activity.estimated_leave_sod
                ):
                    _err(
                        errors,
                        C.E_CURRENT_ACTIVITY_INCONSISTENT,
                        f"当前活动 {activity.node_id} 与当前时刻不一致：要求 visit_start_sod <= current_sod <= estimated_leave_sod",
                        node_id=activity.node_id,
                        expected="visit_start_sod <= current_sod <= estimated_leave_sod",
                        actual=(activity.visit_start_sod, execution.current_sod, activity.estimated_leave_sod),
                    )
            if activity_id_ok and execution.current_location_id in nodes and activity.node_id != execution.current_location_id:
                _err(
                    errors,
                    C.E_CURRENT_LOCATION_MISMATCH,
                    f"当前地点 {execution.current_location_id} 与当前活动节点 {activity.node_id} 不一致",
                    node_id=activity.node_id,
                    expected=activity.node_id,
                    actual=execution.current_location_id,
                )

    order = _as_tuple(request.order) or ()
    for node_id in order:
        if node_id in seen_visit:
            _err(
                errors,
                C.E_VISITED_NODE_IN_ORDER,
                f"已访问景点 {node_id} 不能重新作为待执行景点",
                node_id=node_id,
            )
        if activity is not None and isinstance(activity, CurrentActivity) and node_id == activity.node_id:
            _err(
                errors,
                C.E_CURRENT_ACTIVITY_IN_ORDER,
                f"当前仍在游览的 {node_id} 不能同时出现在待执行顺序中",
                node_id=node_id,
            )

    done = _as_tuple(execution.rests_done)
    if done is None:
        _err(errors, C.E_TYPE_ERROR, "execution.rests_done 必须是元组或列表", detail="rests_done")
        done = ()
    done_intervals = _check_rest_facts(
        done, "execution.rests_done", errors, execution.current_sod, C.E_REST_DONE_OVERLAP
    )

    missed = _as_tuple(execution.rests_missed)
    if missed is None:
        _err(errors, C.E_TYPE_ERROR, "execution.rests_missed 必须是元组或列表", detail="rests_missed")
        missed = ()
    missed_intervals = _check_rest_facts(
        missed, "execution.rests_missed", errors, execution.current_sod, C.E_REST_MISSED_OVERLAP
    )

    for done_interval in done_intervals:
        for missed_interval in missed_intervals:
            if (
                done_interval.start_sod < missed_interval.end_sod
                and missed_interval.start_sod < done_interval.end_sod
            ):
                _err(
                    errors,
                    C.E_REST_DONE_AND_MISSED,
                    f"同一休息区间不能既已完成又已错过："
                    f"[{max(done_interval.start_sod, missed_interval.start_sod)}, "
                    f"{min(done_interval.end_sod, missed_interval.end_sod)})",
                    detail="rests_done/rests_missed",
                )

    deviations = _as_tuple(execution.history_deviations)
    if deviations is None:
        _err(errors, C.E_TYPE_ERROR, "execution.history_deviations 必须是元组或列表", detail="history_deviations")
        deviations = ()
    for index, deviation in enumerate(deviations):
        field_name = f"execution.history_deviations[{index}]"
        if not isinstance(deviation, HistoryDeviation):
            _err(errors, C.E_TYPE_ERROR, f"{field_name} 必须是 HistoryDeviation", detail=field_name)
            continue
        if not isinstance(deviation.kind, str) or not deviation.kind:
            _err(errors, C.E_HISTORY_DEVIATION_INVALID, f"{field_name}.kind 必须是非空字符串", detail=field_name)
        if not isinstance(deviation.detail, str) or not deviation.detail:
            _err(errors, C.E_HISTORY_DEVIATION_INVALID, f"{field_name}.detail 必须是非空字符串", detail=field_name)
        for name, value in (("amount_cents", deviation.amount_cents), ("seconds", deviation.seconds)):
            if value is None:
                continue
            if not _is_int(value) or value < 0:
                _err(
                    errors,
                    C.E_HISTORY_DEVIATION_INVALID,
                    f"{field_name}.{name} 必须是 >= 0 的整数",
                    detail=field_name,
                )


def validate_request(request: CalcRequest) -> tuple[Conflict, ...]:
    """返回结构化输入错误；空元组表示输入通过校验。"""

    errors: list[Conflict] = []
    if not isinstance(request, CalcRequest):
        raise TypeError("calculate() 需要 CalcRequest，实际收到 %r" % type(request).__name__)

    _validate_scalars(request, errors)
    nodes = _validate_nodes(request, errors)
    origin_ok = _check_id(request.origin_id, "origin_id", errors)
    if origin_ok and request.origin_id in nodes and nodes[request.origin_id].kind != KIND_ORIGIN:
        _err(
            errors,
            C.E_ORIGIN_KIND_MISMATCH,
            f"origin_id 指向的节点 {request.origin_id} 不是起点",
            node_id=request.origin_id,
        )
    elif origin_ok and request.origin_id not in nodes and nodes:
        _err(errors, C.E_UNKNOWN_NODE_ID, f"origin_id 不存在：{request.origin_id!r}", node_id=request.origin_id)
    if request.destination_id is not None and _check_id(request.destination_id, "destination_id", errors):
        if request.destination_id not in nodes:
            _err(errors, C.E_UNKNOWN_NODE_ID, "当日终点缺少节点资料", node_id=request.destination_id)

    _validate_legs(request, errors, nodes)
    _validate_lists(request, errors, nodes)
    _validate_rests(request, errors)
    _validate_execution(request, errors, nodes)
    return tuple(errors)
