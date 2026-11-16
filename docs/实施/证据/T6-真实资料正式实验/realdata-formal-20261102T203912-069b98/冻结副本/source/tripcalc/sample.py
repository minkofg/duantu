"""T0 合成样例适配器。

只负责把样例 JSON 转成核算核心的数据类；核心不感知 JSON 元数据、dataset_id 或夹具。
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from pathlib import Path

from .model import (
    Duration,
    Interval,
    LegSnapshot,
    Money,
    NodeSnapshot,
    ValueStatus,
)


@dataclass(frozen=True)
class SampleDataset:
    """样例快照。raw 仅供适配器再次应用夹具使用，不进入核算核心。"""

    dataset_id: str
    dataset_version: str
    source_path: str
    nodes: tuple[NodeSnapshot, ...]
    legs: tuple[LegSnapshot, ...]
    raw: dict


def _status(value: object) -> object:
    try:
        return ValueStatus(value)
    except ValueError:
        return value


def _parse_nodes(raw_nodes) -> tuple[NodeSnapshot, ...]:
    nodes = []
    for item in raw_nodes:
        window_status = _status(item["open_window_status"])
        windows: tuple[Interval, ...] = ()
        raw_window = item.get("open_window")
        if isinstance(raw_window, dict):
            windows = (
                Interval(
                    int(raw_window["open_start_sod"]),
                    int(raw_window["open_end_sod"]),
                    str(raw_window.get("display", "")),
                ),
            )
        nodes.append(
            NodeSnapshot(
                node_id=str(item["node_id"]),
                name=str(item.get("name", "")),
                kind=str(item["kind"]),
                enabled=bool(item.get("enabled", True)),
                tags=tuple(str(tag) for tag in item.get("tags", ())),
                ticket=Money(_status(item["ticket_price_status"]), item.get("ticket_price_cents")),
                visit_duration=Duration(_status(item["visit_duration_status"]), item.get("visit_duration_seconds")),
                open_windows=windows,
                open_windows_status=window_status,
                requires_reservation=bool(item.get("requires_reservation", False)),
                rest_allowed=bool(item.get("rest_allowed", False)),
            )
        )
    return tuple(nodes)


def _parse_legs(raw_legs) -> tuple[LegSnapshot, ...]:
    return tuple(
        LegSnapshot(str(item["from_node_id"]), str(item["to_node_id"]), int(item["duration_seconds"]))
        for item in raw_legs
    )


def _build(raw: dict, source_path: str) -> SampleDataset:
    return SampleDataset(
        dataset_id=str(raw["dataset_id"]),
        dataset_version=str(raw["dataset_version"]),
        source_path=source_path,
        nodes=_parse_nodes(raw["nodes"]),
        legs=_parse_legs(raw["transport"]),
        raw=raw,
    )


def load_sample(path: str | Path) -> SampleDataset:
    """读取 T0 合成样例 JSON。"""

    source = Path(path)
    raw = json.loads(source.read_text(encoding="utf-8"))
    return _build(raw, str(source))


def list_fixtures(dataset: SampleDataset) -> tuple[str, ...]:
    return tuple(str(fixture["fixture_id"]) for fixture in dataset.raw.get("boundary_fixtures", ()))


def apply_fixture(dataset: SampleDataset, fixture_id: str) -> SampleDataset:
    """在样例副本上应用边界夹具，返回新的样例快照；原对象不变。"""

    raw = copy.deepcopy(dataset.raw)
    fixture = next((f for f in raw.get("boundary_fixtures", ()) if f["fixture_id"] == fixture_id), None)
    if fixture is None:
        raise KeyError(f"未知夹具：{fixture_id}")

    operation = fixture["operation"]
    if operation == "remove_transport":
        key = (fixture["from_node_id"], fixture["to_node_id"])
        before = len(raw["transport"])
        raw["transport"] = [
            leg
            for leg in raw["transport"]
            if (leg["from_node_id"], leg["to_node_id"]) != key
        ]
        if len(raw["transport"]) == before:
            raise KeyError(f"夹具 {fixture_id} 要求移除的路段不存在：{key}")
    elif operation == "override_node_field":
        node_id = fixture["node_id"]
        for node in raw["nodes"]:
            if node["node_id"] == node_id:
                node.update(fixture["override"])
                break
        else:
            raise KeyError(f"夹具 {fixture_id} 引用的节点不存在：{node_id}")
    else:
        raise ValueError(f"不支持的夹具操作：{operation}")

    return _build(raw, dataset.source_path)


def node_by_id(dataset: SampleDataset, node_id: str) -> NodeSnapshot:
    for node in dataset.nodes:
        if node.node_id == node_id:
            return node
    raise KeyError(node_id)


def leg_seconds(dataset: SampleDataset, from_node_id: str, to_node_id: str) -> int:
    for leg in dataset.legs:
        if leg.from_node_id == from_node_id and leg.to_node_id == to_node_id:
            return leg.seconds
    raise KeyError((from_node_id, to_node_id))
