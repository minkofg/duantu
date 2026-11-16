"""用**新客户端**重新查询本地 OSRM，与既有五点验证证据逐对比较（只读 + 只写证据）。

用途：验证 `experiments/realdata.py` 的 Table 解析、有向保留与取整口径与既有证据一致。
不写数据库、不发真实模型请求、不使用商业地图。
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from experiments import realdata as rd  # noqa: E402

EVIDENCE_DIR = ROOT / "docs" / "实施" / "证据" / "T6-OSRM五点验证"
OUT_DIR = ROOT / "docs" / "实施" / "证据" / "T6-真实资料准备"


def load_recorded() -> dict[tuple[str, str], dict]:
    rows: dict[tuple[str, str], dict] = {}
    with (EVIDENCE_DIR / "五点有向交通.csv").open(encoding="utf8") as handle:
        for row in csv.DictReader(handle):
            rows[(row["from"], row["to"])] = {
                "distance_m": float(row["distance_m"]),
                "duration_s": float(row["duration_s"]),
                "road_pair_known": row["road_pair_known"] == "True",
            }
    return rows


def main() -> int:
    samples = json.loads((EVIDENCE_DIR / "五场馆样点.json").read_text(encoding="utf8"))
    recorded = load_recorded()
    client = rd.OsrmClient()
    nodes = [
        {
            "code": item["code"],
            "name": item["name"],
            "kind": "attraction",
            "position": {
                "status": "known",
                "source_kind": "osm_polygon_centroid",
                "lon": item["matrix_source_road_position"][0],
                "lat": item["matrix_source_road_position"][1],
            },
        }
        for item in samples
    ]
    anchors = {
        item["code"]: {
            "lon": item["matrix_source_road_position"][0],
            "lat": item["matrix_source_road_position"][1],
            "snap_distance_m": float((item.get("nearest_driving_road") or {}).get("distance_m") or 0.0),
            "road_name": "",
            "source_kind": "osrm_nearest_driving_road",
            "note": "沿用既有证据落点，便于逐对比较",
        }
        for item in samples
    }
    matrix = rd.build_matrix(nodes, anchors, client=client)
    by_pair = {(row["from"], row["to"]): row for row in matrix["pairs"]}

    comparisons = []
    mismatches = []
    for key, old in sorted(recorded.items()):
        new = by_pair.get(key)
        if new is None:
            mismatches.append({"pair": list(key), "reason": "新客户端未返回该点对"})
            continue
        distance_delta = round(new["distance_m_raw"] - old["distance_m"], 3)
        duration_delta = round(new["duration_s_raw"] - old["duration_s"], 3)
        row = {
            "pair": list(key),
            "recorded_distance_m": old["distance_m"],
            "new_distance_m": new["distance_m_raw"],
            "distance_delta_m": distance_delta,
            "recorded_duration_s": old["duration_s"],
            "new_duration_s": new["duration_s_raw"],
            "duration_delta_s": duration_delta,
            "seconds_int": new["seconds_int"],
            "rounding_ok": new["seconds_int"] >= int(old["duration_s"]),
            "match": abs(distance_delta) <= 0.5 and abs(duration_delta) <= 0.5,
        }
        comparisons.append(row)
        if not row["match"] or not row["rounding_ok"]:
            mismatches.append(row)

    result = {
        "checked_on": rd.RESOURCE_DATE,
        "client": "experiments.realdata.OsrmClient",
        "engine": rd.OSRM_ENGINE_NOTE,
        "recorded_source": str(EVIDENCE_DIR / "五点有向交通.csv"),
        "pairs_checked": len(comparisons),
        "mismatches": len(mismatches),
        "direction_preserved": any(
            by_pair[(a, b)]["seconds_int"] != by_pair[(b, a)]["seconds_int"]
            for a, b in recorded
            if (b, a) in by_pair
        ),
        "comparisons": comparisons,
        "mismatch_detail": mismatches,
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = OUT_DIR / "五点复核-新客户端对照.json"
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    print(
        json.dumps(
            {
                "pairs_checked": result["pairs_checked"],
                "mismatches": result["mismatches"],
                "direction_preserved": result["direction_preserved"],
                "evidence": str(out_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if result["mismatches"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
