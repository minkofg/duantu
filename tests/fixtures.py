"""测试夹具：构造输入与独立预期。

所有预期值都来自 T0 独立手算（docs/实施/合成样例与独立手算.md）与核算合同本身，
不由核算器输出反推。
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tripcalc import (  # noqa: E402
    KIND_ATTRACTION,
    KIND_ORIGIN,
    MODE_INITIAL,
    MODE_REMAINING,
    CalcRequest,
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
    load_sample,
)

SAMPLE_PATH = ROOT / "data" / "synthetic" / "SYN-DS-T0-v1.json"

# T0 手算用到的常量（来自合成样例，与 docs/实施/合成样例与独立手算.md 一致）
REST_NOON = Interval(43200, 46800, "午休")  # 12:00-13:00
REST_AFTERNOON = Interval(50400, 52200, "午后休息")  # 14:00-14:30

HC1_DEPART_SOD = 35100  # 09:45
HC1_FINISH_SOD = 53940  # 14:59
HC1_DEADLINE_SOD = 64800  # 18:00
HC2_DEPART_SOD = 40500  # 11:15 出发，11:30 到达 SYN-A
HC2_FINISH_SOD = 54960  # 15:16
HC3_FINISH_SOD = 49680  # 13:48

_SAMPLE_CACHE = {}


def base_dataset():
    if "base" not in _SAMPLE_CACHE:
        _SAMPLE_CACHE["base"] = load_sample(SAMPLE_PATH)
    return _SAMPLE_CACHE["base"]


def dataset_with_fixture(fixture_id: str):
    from tripcalc import apply_fixture

    key = "fixture:" + fixture_id
    if key not in _SAMPLE_CACHE:
        _SAMPLE_CACHE[key] = apply_fixture(base_dataset(), fixture_id)
    return _SAMPLE_CACHE[key]


def replace_node(nodes, node_id: str, **changes):
    return tuple(
        dataclasses.replace(node, **changes) if node.node_id == node_id else node for node in nodes
    )


def initial_request(
    *,
    order=("SYN-A", "SYN-B"),
    depart_sod=HC1_DEPART_SOD,
    deadline_sod=HC1_DEADLINE_SOD,
    budget_cents=5000,
    candidates=("SYN-A", "SYN-B"),
    must_visit=("SYN-A",),
    interests=("历史", "自然"),
    reservations=(),
    rests=(REST_NOON,),
    nodes=None,
    legs=None,
    origin_id="SYN-O0",
    request_id="REQ-INITIAL",
):
    dataset = base_dataset()
    return CalcRequest(
        request_id=request_id,
        mode=MODE_INITIAL,
        date="2026-10-24",
        origin_id=origin_id,
        depart_sod=depart_sod,
        deadline_sod=deadline_sod,
        budget_cents=budget_cents,
        candidate_ids=tuple(candidates),
        must_visit_ids=tuple(must_visit),
        interest_tags=tuple(interests),
        confirmed_reservation_ids=tuple(reservations),
        rest_intervals=tuple(rests),
        nodes=nodes if nodes is not None else dataset.nodes,
        legs=legs if legs is not None else dataset.legs,
        order=tuple(order),
        execution=None,
    )


def remaining_request(
    *,
    order=(),
    current_sod,
    current_location_id,
    visits=(),
    payments=(),
    current_activity=None,
    rests_done=(),
    rests_missed=(),
    history_deviations=(),
    deadline_sod=HC1_DEADLINE_SOD,
    budget_cents=5000,
    candidates=("SYN-A", "SYN-B", "SYN-C", "SYN-D", "SYN-E"),
    must_visit=(),
    interests=("历史", "自然"),
    reservations=(),
    rests=(),
    nodes=None,
    legs=None,
    origin_id="SYN-O0",
    request_id="REQ-REMAINING",
):
    dataset = base_dataset()
    return CalcRequest(
        request_id=request_id,
        mode=MODE_REMAINING,
        date="2026-10-24",
        origin_id=origin_id,
        depart_sod=0,
        deadline_sod=deadline_sod,
        budget_cents=budget_cents,
        candidate_ids=tuple(candidates),
        must_visit_ids=tuple(must_visit),
        interest_tags=tuple(interests),
        confirmed_reservation_ids=tuple(reservations),
        rest_intervals=tuple(rests),
        nodes=nodes if nodes is not None else dataset.nodes,
        legs=legs if legs is not None else dataset.legs,
        order=tuple(order),
        execution=ExecutionSnapshot(
            current_sod=current_sod,
            current_location_id=current_location_id,
            visits=tuple(visits),
            payments=tuple(payments),
            current_activity=current_activity,
            rests_done=tuple(rests_done),
            rests_missed=tuple(rests_missed),
            history_deviations=tuple(history_deviations),
        ),
    )


def make_node(
    node_id: str,
    *,
    kind=KIND_ATTRACTION,
    name=None,
    enabled=True,
    tags=(),
    ticket=None,
    duration=None,
    windows=((28800, 61200),),
    window_status=ValueStatus.KNOWN,
    requires_reservation=False,
    rest_allowed=False,
    last_entry_sod=None,
    entry_window=None,
):
    return NodeSnapshot(
        node_id=node_id,
        name=name or node_id,
        kind=kind,
        enabled=enabled,
        tags=tuple(tags),
        ticket=Money.known(0) if ticket is None else ticket,
        visit_duration=Duration.known(3600) if duration is None else duration,
        open_windows=tuple(Interval(start, end) for start, end in windows),
        open_windows_status=window_status,
        requires_reservation=requires_reservation,
        rest_allowed=rest_allowed,
        last_entry_sod=last_entry_sod,
        entry_window=entry_window,
    )


def make_origin(origin_id="SYN-O0", *, rest_allowed=True):
    return NodeSnapshot(
        node_id=origin_id,
        name="起点",
        kind=KIND_ORIGIN,
        enabled=True,
        tags=(),
        ticket=Money.not_applicable(),
        visit_duration=Duration.not_applicable(),
        open_windows=(),
        open_windows_status=ValueStatus.NOT_APPLICABLE,
        requires_reservation=False,
        rest_allowed=rest_allowed,
    )


def simple_world(attraction, *, origin_id="SYN-O0", origin_rest_allowed=True, leg_in=900, leg_out=900):
    """一个起点 + 一个景点的最小世界，路段正反分别给出。"""

    origin = make_origin(origin_id, rest_allowed=origin_rest_allowed)
    nodes = (origin, attraction)
    legs = (
        LegSnapshot(origin_id, attraction.node_id, leg_in),
        LegSnapshot(attraction.node_id, origin_id, leg_out),
    )
    return nodes, legs


def complete_legs(node_ids, seconds_map=None, default_seconds=600):
    seconds_map = seconds_map or {}
    return tuple(
        LegSnapshot(a, b, seconds_map.get((a, b), default_seconds))
        for a in node_ids
        for b in node_ids
        if a != b
    )


__all__ = [
    "ROOT",
    "SAMPLE_PATH",
    "REST_NOON",
    "REST_AFTERNOON",
    "HC1_DEPART_SOD",
    "HC1_FINISH_SOD",
    "HC1_DEADLINE_SOD",
    "HC2_DEPART_SOD",
    "HC2_FINISH_SOD",
    "HC3_FINISH_SOD",
    "base_dataset",
    "dataset_with_fixture",
    "replace_node",
    "initial_request",
    "remaining_request",
    "make_node",
    "make_origin",
    "simple_world",
    "complete_legs",
    "CurrentActivity",
    "Duration",
    "HistoryDeviation",
    "Interval",
    "LegSnapshot",
    "Money",
    "NodeSnapshot",
    "Payment",
    "ValueStatus",
    "VisitRecord",
    "MODE_INITIAL",
    "MODE_REMAINING",
    "KIND_ATTRACTION",
    "KIND_ORIGIN",
]
