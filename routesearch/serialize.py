"""搜索输入的显式序列化 / 反序列化。

持久化的运行记录必须能**还原当时实际搜索用的完整不可变输入**，
不能靠重读当前业务表来冒充旧快照。本模块只做纯数据转换：
不访问数据库、不读当前条件/资料/执行事实。
"""

from __future__ import annotations

from typing import Any

from tripcalc import (
    CurrentActivity,
    Duration,
    ExecutionSnapshot,
    HistoryDeviation,
    Interval,
    LegSnapshot,
    Money,
    NodeSnapshot,
    Payment,
    ValueStatus,
    VisitRecord,
)

from .model import SearchInput

SCHEMA_VERSION = 1


def _status(value) -> ValueStatus:
    if isinstance(value, ValueStatus):
        return value
    try:
        return ValueStatus(value)
    except (ValueError, TypeError):
        return ValueStatus.UNKNOWN


def _status_text(value) -> str:
    """枚举的稳定文本：取 `.value`，不能用 `str()`（会得到 `ValueStatus.KNOWN`）。"""

    inner = getattr(value, "value", value)
    return str(inner)


def _money(payload: dict) -> Money:
    return Money(_status(payload.get("status")), payload.get("cents"))


def _duration(payload: dict) -> Duration:
    return Duration(_status(payload.get("status")), payload.get("seconds"))


def _interval(payload: dict) -> Interval:
    return Interval(int(payload["start_sod"]), int(payload["end_sod"]), str(payload.get("label", "")))


def _interval_payload(interval: Interval) -> dict:
    return {"start_sod": interval.start_sod, "end_sod": interval.end_sod, "label": interval.label}


def node_to_dict(node: NodeSnapshot) -> dict:
    return {
        "node_id": node.node_id,
        "name": node.name,
        "kind": node.kind,
        "enabled": bool(node.enabled),
        "tags": list(node.tags),
        "ticket": {"status": _status_text(node.ticket.status), "cents": node.ticket.cents},
        "visit_duration": {
            "status": _status_text(node.visit_duration.status),
            "seconds": node.visit_duration.seconds,
        },
        "open_windows": [_interval_payload(item) for item in node.open_windows],
        "open_windows_status": _status_text(node.open_windows_status),
        "requires_reservation": bool(node.requires_reservation),
        "rest_allowed": bool(node.rest_allowed),
        "last_entry_sod": node.last_entry_sod,
        "entry_window": None if node.entry_window is None else _interval_payload(node.entry_window),
    }


def node_from_dict(payload: dict) -> NodeSnapshot:
    entry = payload.get("entry_window")
    return NodeSnapshot(
        node_id=str(payload["node_id"]),
        name=str(payload.get("name", "")),
        kind=str(payload["kind"]),
        enabled=bool(payload.get("enabled", True)),
        tags=tuple(str(item) for item in payload.get("tags", ())),
        ticket=_money(payload.get("ticket") or {}),
        visit_duration=_duration(payload.get("visit_duration") or {}),
        open_windows=tuple(_interval(item) for item in payload.get("open_windows", ())),
        open_windows_status=_status(payload.get("open_windows_status")),
        requires_reservation=bool(payload.get("requires_reservation", False)),
        rest_allowed=bool(payload.get("rest_allowed", False)),
        last_entry_sod=payload.get("last_entry_sod"),
        entry_window=None if entry is None else _interval(entry),
    )


def execution_to_dict(execution: ExecutionSnapshot | None) -> dict | None:
    if execution is None:
        return None
    return {
        "current_sod": execution.current_sod,
        "current_location_id": execution.current_location_id,
        "visits": [
            {
                "node_id": item.node_id,
                "arrive_sod": item.arrive_sod,
                "visit_start_sod": item.visit_start_sod,
                "leave_sod": item.leave_sod,
                "result": item.result,
            }
            for item in execution.visits
        ],
        "payments": [
            {"node_id": item.node_id, "amount": {"status": _status_text(item.amount.status), "cents": item.amount.cents}}
            for item in execution.payments
        ],
        "current_activity": None
        if execution.current_activity is None
        else {
            "node_id": execution.current_activity.node_id,
            "visit_start_sod": execution.current_activity.visit_start_sod,
            "estimated_leave_sod": execution.current_activity.estimated_leave_sod,
        },
        "rests_done": [_interval_payload(item) for item in execution.rests_done],
        "rests_missed": [_interval_payload(item) for item in execution.rests_missed],
        "history_deviations": [
            {
                "kind": item.kind,
                "detail": item.detail,
                "node_id": item.node_id,
                "amount_cents": item.amount_cents,
                "seconds": item.seconds,
            }
            for item in execution.history_deviations
        ],
    }


def execution_from_dict(payload: dict | None) -> ExecutionSnapshot | None:
    if payload is None:
        return None
    activity = payload.get("current_activity")
    return ExecutionSnapshot(
        current_sod=int(payload["current_sod"]),
        current_location_id=str(payload["current_location_id"]),
        visits=tuple(
            VisitRecord(
                node_id=str(item["node_id"]),
                arrive_sod=item.get("arrive_sod"),
                visit_start_sod=item.get("visit_start_sod"),
                leave_sod=item.get("leave_sod"),
                result=item.get("result"),
            )
            for item in payload.get("visits", ())
        ),
        payments=tuple(
            Payment(str(item["node_id"]), _money(item.get("amount") or {}))
            for item in payload.get("payments", ())
        ),
        current_activity=None
        if activity is None
        else CurrentActivity(
            node_id=str(activity["node_id"]),
            visit_start_sod=int(activity["visit_start_sod"]),
            estimated_leave_sod=int(activity["estimated_leave_sod"]),
        ),
        rests_done=tuple(_interval(item) for item in payload.get("rests_done", ())),
        rests_missed=tuple(_interval(item) for item in payload.get("rests_missed", ())),
        history_deviations=tuple(
            HistoryDeviation(
                kind=str(item["kind"]),
                detail=str(item.get("detail", "")),
                node_id=item.get("node_id"),
                amount_cents=item.get("amount_cents"),
                seconds=item.get("seconds"),
            )
            for item in payload.get("history_deviations", ())
        ),
    )


def input_to_dict(search_input: SearchInput) -> dict:
    """把搜索输入落成可持久化的普通字典（不依赖当前业务表）。"""

    return {
        "schema_version": SCHEMA_VERSION,
        "mode": search_input.mode,
        "date": search_input.date,
        "origin_id": search_input.origin_id,
        "depart_sod": search_input.depart_sod,
        "deadline_sod": search_input.deadline_sod,
        "budget_cents": search_input.budget_cents,
        "interest_tags": list(search_input.interest_tags),
        "reservation_ids": list(search_input.reservation_ids),
        "rest_intervals": [_interval_payload(item) for item in search_input.rest_intervals],
        "nodes": [node_to_dict(item) for item in search_input.nodes],
        "legs": [
            {"from_node_id": item.from_node_id, "to_node_id": item.to_node_id, "seconds": item.seconds}
            for item in search_input.legs
        ],
        "searchable_ids": list(search_input.searchable_ids),
        "candidate_ids": list(search_input.candidate_ids),
        "must_visit_ids": list(search_input.must_visit_ids),
        "adapter_conflicts": [dict(item) for item in search_input.adapter_conflicts],
        # 逐节点阻断项也要持久化：重放必须能还原当时**逐条路线**适用的完备性依据
        "node_blocks": [[str(node_id), dict(item)] for node_id, item in search_input.node_blocks],
        "seed_routes": [list(route) for route in search_input.seed_routes],
        "seed_sources": list(search_input.seed_sources),
        "fixed_order": list(search_input.fixed_order),
        "execution": execution_to_dict(search_input.execution),
        "snapshot_key": search_input.snapshot_key,
        "dataset_note": search_input.dataset_note,
        "request_id": search_input.request_id,
        **({"destination_id": search_input.destination_id, "allow_empty_day": search_input.allow_empty_day}
           if search_input.destination_id or search_input.allow_empty_day else {}),
    }


def input_from_dict(payload: dict[str, Any]) -> SearchInput:
    """从持久化字典还原搜索输入；不读取任何当前业务数据。"""

    if not payload:
        raise ValueError("缺少持久化的搜索输入，无法重放。")
    return SearchInput(
        mode=str(payload["mode"]),
        date=str(payload["date"]),
        origin_id=str(payload["origin_id"]),
        depart_sod=int(payload["depart_sod"]),
        deadline_sod=int(payload["deadline_sod"]),
        budget_cents=int(payload["budget_cents"]),
        interest_tags=tuple(str(item) for item in payload.get("interest_tags", ())),
        reservation_ids=tuple(str(item) for item in payload.get("reservation_ids", ())),
        rest_intervals=tuple(_interval(item) for item in payload.get("rest_intervals", ())),
        nodes=tuple(node_from_dict(item) for item in payload.get("nodes", ())),
        legs=tuple(
            LegSnapshot(str(item["from_node_id"]), str(item["to_node_id"]), int(item["seconds"]))
            for item in payload.get("legs", ())
        ),
        searchable_ids=tuple(str(item) for item in payload.get("searchable_ids", ())),
        candidate_ids=tuple(str(item) for item in payload.get("candidate_ids", ())),
        must_visit_ids=tuple(str(item) for item in payload.get("must_visit_ids", ())),
        adapter_conflicts=tuple(dict(item) for item in payload.get("adapter_conflicts", ())),
        # 旧快照没有这个键时按空元组处理：仍然可以重放，只是没有逐节点阻断项
        node_blocks=tuple(
            (str(item[0]), dict(item[1]))
            for item in payload.get("node_blocks", ())
            if isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[1], dict)
        ),
        seed_routes=tuple(tuple(str(code) for code in route) for route in payload.get("seed_routes", ())),
        seed_sources=tuple(str(item) for item in payload.get("seed_sources", ())),
        fixed_order=tuple(str(item) for item in payload.get("fixed_order", ())),
        execution=execution_from_dict(payload.get("execution")),
        snapshot_key=str(payload.get("snapshot_key", "")),
        dataset_note=str(payload.get("dataset_note", "")),
        request_id=str(payload.get("request_id", "replay")),
        destination_id=payload.get("destination_id"),
        allow_empty_day=bool(payload.get("allow_empty_day")),
    )


__all__ = [
    "SCHEMA_VERSION",
    "execution_from_dict",
    "execution_to_dict",
    "input_from_dict",
    "input_to_dict",
    "node_from_dict",
    "node_to_dict",
]
