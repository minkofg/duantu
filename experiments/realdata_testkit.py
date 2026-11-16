# -*- coding: utf-8 -*-
"""测试辅助：为给定快照构造**测试用**矩阵（不查 OSRM），供桥接回归使用。"""

from __future__ import annotations


def fake_matrix(snapshot: dict, *, seconds_step: int = 60) -> dict:
    """在**有位置**的节点之间生成双向路段（仅测试用；不代表真实路况）。"""

    codes = [
        node["code"]
        for node in snapshot["nodes"]
        if (node.get("position") or {}).get("status") == "known"
    ]
    pairs = []
    for index, source in enumerate(codes):
        for offset, target in enumerate(codes):
            if source == target:
                continue
            pairs.append(
                {
                    "from": source,
                    "to": target,
                    "distance_m_raw": float(1000 + 100 * abs(index - offset)),
                    "duration_s_raw": float(seconds_step * (1 + abs(index - offset)) + 0.4),
                    "distance_m_int": 1000 + 100 * abs(index - offset) + 1,
                    "seconds_int": seconds_step * (1 + abs(index - offset)) + 1,
                    "direction_kept": True,
                    "source": "test-only-fake-matrix（非真实路况）",
                    "source_date": "2026-10-30",
                    "live_traffic": False,
                    "entrance_verified": False,
                    "from_anchor": {"lon": 0.0, "lat": 0.0, "snap_distance_m": 0.0, "road_name": "", "source_kind": "test", "note": ""},
                    "to_anchor": {"lon": 0.0, "lat": 0.0, "snap_distance_m": 0.0, "road_name": "", "source_kind": "test", "note": ""},
                }
            )
    return {
        "generated_on": "2026-10-30",
        "engine": "test-only-fake-matrix",
        "profile": "driving",
        "license_note": "test",
        "rounding_rule": "test",
        "nodes": codes,
        "pairs": pairs,
        "unknown_pairs": [],
        "note": "测试用矩阵",
    }
