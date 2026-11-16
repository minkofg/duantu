from __future__ import annotations

import csv
import json
import math
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path


CODE_ROOT = Path(r"D:\ai\deepseek\毕业设计")
sys.path.insert(0, str(CODE_ROOT))
from experiments import realdata as rd  # noqa: E402


DOCS = Path(r"D:\ai\gpt-code\毕业设计\docs\实施\T6-准备阶段")
OUTPUT_ROOT = Path(os.environ.get(
    "CODEX_V7_OUTPUT_ROOT",
    str(CODE_ROOT / "experiments" / "artifacts" / "codex_v7_staging"),
))
RESOURCES_PATH = DOCS / "真实景点资料-20261031.7-review.json"
V6_MATRIX_PATH = DOCS / "REAL-DS-CS-2026-10-30.6-review-有向交通矩阵.json"
MATRIX_PATH = OUTPUT_ROOT / "REAL-DS-CS-2026-10-31.7-review-有向交通矩阵.json"
MATRIX_CSV_PATH = OUTPUT_ROOT / "REAL-DS-CS-2026-10-31.7-review-有向交通.csv"
SNAPSHOT_PATH = OUTPUT_ROOT / "REAL-DS-CS-2026-10-31.7-review-编译快照.json"
PREVIEW_PATH = OUTPUT_ROOT / "REAL-DS-CS-2026-10-31.7-review-catalog导入预览.json"
SEARCH_INPUT_PATH = OUTPUT_ROOT / "REAL-DS-CS-2026-10-31.7-review-统一核算输入.json"
SOURCE_TABLE_PATH = OUTPUT_ROOT / "REAL-DS-CS-2026-10-31.7-review-资料来源表.csv"
STATS_PATH = OUTPUT_ROOT / "REAL-DS-CS-2026-10-31.7-review-字段缺项与规划统计.json"
DATE_CHECKS_PATH = OUTPUT_ROOT / "REAL-DS-CS-2026-10-31.7-review-日期可用性.json"
DRY_RUN_PATH = OUTPUT_ROOT / "REAL-DS-CS-2026-10-31.7-review-路网dry-run.md"
OSRM_BASE = "http://127.0.0.1:5001"
SOURCE_DATE = "2026-10-31"
ORIGIN = "CS-START-PRESET-01"
EXCLUDED_DRIVE_CODE = "CS-REAL-29"
NEW_CODE = "CS-REAL-31"
DATE_CASES = ("2026-10-31", "2026-11-01", "2026-11-02", "2026-11-15")


def get_json(path: str) -> dict:
    request = urllib.request.Request(path, headers={"User-Agent": "Codex-Luna-v7-local-dry-run"})
    # This script only targets the already-running local OSRM service. Bypass any
    # process HTTP proxy so 127.0.0.1 is not forwarded to an upstream gateway.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))


def nearest_anchor(node: dict) -> dict:
    position = node["position"]
    url = (
        f"{OSRM_BASE}/nearest/v1/driving/"
        f"{position['lon']:.8f},{position['lat']:.8f}?number=1"
    )
    data = get_json(url)
    if data.get("code") != "Ok" or not data.get("waypoints"):
        raise RuntimeError(f"OSRM nearest failed for {node['code']}: {data}")
    waypoint = data["waypoints"][0]
    lon, lat = waypoint["location"]
    return {
        "lon": float(lon),
        "lat": float(lat),
        "snap_distance_m": float(waypoint["distance"]),
        "road_name": str(waypoint.get("name") or ""),
        "source_kind": "osrm_nearest_driving_road",
        "note": "驾车道路吸附点；不代表场馆停车/下客入口",
    }


def route_row(source: str, target: str, source_anchor: dict, target_anchor: dict) -> dict:
    coordinate_path = (
        f"{source_anchor['lon']:.8f},{source_anchor['lat']:.8f};"
        f"{target_anchor['lon']:.8f},{target_anchor['lat']:.8f}"
    )
    query = urllib.parse.urlencode({"overview": "false", "steps": "false", "alternatives": "false"})
    data = get_json(f"{OSRM_BASE}/route/v1/driving/{coordinate_path}?{query}")
    if data.get("code") != "Ok" or not data.get("routes"):
        raise RuntimeError(f"OSRM route failed for {source} -> {target}: {data}")
    route = data["routes"][0]
    return {
        "from": source,
        "to": target,
        "from_anchor": source_anchor,
        "to_anchor": target_anchor,
        "distance_m_raw": float(route["distance"]),
        "duration_s_raw": float(route["duration"]),
        "distance_m_int": math.ceil(float(route["distance"])),
        "seconds_int": math.ceil(float(route["duration"])),
        "direction_kept": True,
        "source": rd.OSRM_ENGINE_NOTE,
        "source_date": SOURCE_DATE,
        "live_traffic": False,
        "entrance_verified": False,
    }


def save_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build_matrix(resources: dict) -> dict:
    if MATRIX_PATH.exists():
        staged = json.loads(MATRIX_PATH.read_text(encoding="utf-8"))
        staged_new = [row for row in staged.get("pairs", []) if row.get("source_date") == SOURCE_DATE]
        staged_reused = [row for row in staged.get("pairs", []) if row.get("source_date") == "2026-10-30"]
        expected_codes = set(staged.get("nodes", []))
        if (
            staged.get("generated_on") == SOURCE_DATE
            and len(expected_codes) == 29
            and NEW_CODE in expected_codes
            and EXCLUDED_DRIVE_CODE not in expected_codes
            and len(staged.get("pairs", [])) == 29 * 28
            and not staged.get("unknown_pairs")
            and len(staged_new) == 56
            and len(staged_reused) == 29 * 28 - 56
            and NEW_CODE in (staged.get("node_anchors") or {})
        ):
            print("reuse verified staged v7 matrix; do not re-request its 56 OSRM directions")
            return staged
        raise RuntimeError("an incomplete or inconsistent staged v7 matrix exists; it was left unchanged")

    old = json.loads(V6_MATRIX_PATH.read_text(encoding="utf-8"))
    old_nodes = [code for code in old["nodes"] if code != EXCLUDED_DRIVE_CODE]
    if EXCLUDED_DRIVE_CODE in old_nodes:
        raise AssertionError("excluded island node leaked into self-drive node set")
    old_pairs = [row for row in old["pairs"] if row["from"] != EXCLUDED_DRIVE_CODE and row["to"] != EXCLUDED_DRIVE_CODE]
    old_unknown = [
        row for row in old.get("unknown_pairs", [])
        if row.get("from") != EXCLUDED_DRIVE_CODE and row.get("to") != EXCLUDED_DRIVE_CODE
    ]
    old_anchors: dict[str, dict] = {}
    for row in old_pairs:
        old_anchors.setdefault(row["from"], row["from_anchor"])
        old_anchors.setdefault(row["to"], row["to_anchor"])
    if set(old_nodes) - set(old_anchors):
        raise AssertionError(f"saved v6 road anchors missing: {sorted(set(old_nodes) - set(old_anchors))}")

    new_source = next(node for node in resources["nodes"] if node["code"] == NEW_CODE)
    new_anchor = nearest_anchor(new_source)
    anchors = dict(old_anchors)
    anchors[NEW_CODE] = new_anchor
    codes = sorted(set(old_nodes) | {NEW_CODE})
    pairs = list(old_pairs)
    unknown_pairs = list(old_unknown)
    for other in codes:
        if other == NEW_CODE:
            continue
        for source, target in ((NEW_CODE, other), (other, NEW_CODE)):
            try:
                pairs.append(route_row(source, target, anchors[source], anchors[target]))
            except Exception as exc:
                unknown_pairs.append({
                    "from": source,
                    "to": target,
                    "source_date": SOURCE_DATE,
                    "reason": f"local OSRM route unavailable: {type(exc).__name__}: {exc}",
                })

    matrix = dict(old)
    matrix.update({
        "generated_on": SOURCE_DATE,
        "nodes": codes,
        "node_anchors": anchors,
        "pairs": pairs,
        "unknown_pairs": unknown_pairs,
        "note": (
            "沿用v6中未涉及CS-REAL-29的已验收原始有向OSRM路段；移除橘子洲的车辆方向，"
            "用现有只读OSRM为CS-REAL-31馆舍参考点补双向路段。"
            "WGS84道路锚点不是认证入口；无路方向只记缺失，不用直线/固定速度回填。"
        ),
    })
    save_json(MATRIX_PATH, matrix)
    with MATRIX_CSV_PATH.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=[
            "from", "to", "distance_m_raw", "duration_s_raw", "distance_m_int", "seconds_int",
            "from_anchor", "to_anchor", "source", "source_date", "direction_kept", "entrance_verified",
        ])
        writer.writeheader()
        for row in pairs:
            writer.writerow({key: row.get(key) for key in writer.fieldnames})
        for row in unknown_pairs:
            writer.writerow({"from": row.get("from"), "to": row.get("to"), "source_date": row.get("source_date"), "direction_kept": False})
    return matrix


def build_source_table(resources: dict, snapshot: dict, matrix: dict) -> None:
    raw_nodes = {node["code"]: node for node in resources["nodes"]}
    compiled_nodes = {node["code"]: node for node in snapshot["nodes"]}
    anchor_by_code: dict[str, dict] = {}
    anchor_by_code.update(matrix.get("node_anchors") or {})
    for row in matrix["pairs"]:
        anchor_by_code.setdefault(row["from"], row["from_anchor"])
        anchor_by_code.setdefault(row["to"], row["to_anchor"])

    fields = [
        "input_version", "code", "name", "position_status", "position_source_kind", "position_source_object",
        "position_source_url", "position_source_date", "lon_wgs84", "lat_wgs84", "point_role",
        "road_anchor_lon", "road_anchor_lat", "snap_distance_m", "self_drive_status", "self_drive_reason",
        "ticket_status_in_candidate", "ticket_catalog_status", "ticket_value_kind", "adult_cents",
        "ticket_type_scope", "ticket_source_category", "ticket_source_url", "ticket_source_date",
        "window_compiled_status", "window_applicable_date", "window_display", "schedule_scope",
        "weekday_windows_json", "closed_dates_json", "last_sale_sod", "last_entry_sod", "window_source_category",
        "window_source_url", "window_source_date", "reservation_status", "reservation_required",
        "reservation_source_url", "rest_status", "tags_status", "tags", "taxonomy_key",
        "classification_rationale", "classification_evidence_urls", "unknown_fields",
    ]
    with SOURCE_TABLE_PATH.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for compiled in snapshot["nodes"]:
            code = compiled["code"]
            source = raw_nodes[code]
            position = source.get("position") or {}
            ticket = source.get("ticket") or {}
            window = source.get("window") or {}
            reservation = source.get("reservation") or {}
            classification = source.get("tag_classification") or {}
            anchor = anchor_by_code.get(code) or {}
            eligibility = source.get("self_drive_eligibility") or {"status": "eligible"}
            row = {
                "input_version": resources["version"],
                "code": code,
                "name": source.get("name", compiled.get("name", code)),
                "position_status": position.get("status", "unknown"),
                "position_source_kind": position.get("source_kind", ""),
                "position_source_object": position.get("source_object", ""),
                "position_source_url": position.get("source_url", ""),
                "position_source_date": position.get("source_date", ""),
                "lon_wgs84": position.get("lon"),
                "lat_wgs84": position.get("lat"),
                "point_role": position.get("point_role", ""),
                "road_anchor_lon": anchor.get("lon"),
                "road_anchor_lat": anchor.get("lat"),
                "snap_distance_m": anchor.get("snap_distance_m"),
                "self_drive_status": eligibility.get("status", "eligible"),
                "self_drive_reason": eligibility.get("reason", ""),
                "ticket_status_in_candidate": ticket.get("status", "unknown"),
                "ticket_catalog_status": compiled.get("ticket_price_status", "unknown"),
                "ticket_value_kind": ticket.get("value_kind", ""),
                "adult_cents": ticket.get("adult_cents"),
                "ticket_type_scope": ticket.get("ticket_type_scope", ""),
                "ticket_source_category": ticket.get("source_category", ""),
                "ticket_source_url": ticket.get("source_url", ""),
                "ticket_source_date": ticket.get("page_date", ""),
                "window_compiled_status": compiled.get("open_window_status", "unknown"),
                "window_applicable_date": compiled.get("window_applicable_date", ""),
                "window_display": window.get("display", ""),
                "schedule_scope": window.get("schedule_scope", ""),
                "weekday_windows_json": json.dumps(window.get("weekday_windows") or [], ensure_ascii=False),
                "closed_dates_json": json.dumps(window.get("closed_dates") or [], ensure_ascii=False),
                "last_sale_sod": compiled.get("last_sale_sod"),
                "last_entry_sod": compiled.get("last_entry_sod"),
                "window_source_category": window.get("source_category", ""),
                "window_source_url": window.get("source_url", ""),
                "window_source_date": window.get("page_date", ""),
                "reservation_status": compiled.get("requires_reservation_status", "unknown"),
                "reservation_required": reservation.get("required"),
                "reservation_source_url": reservation.get("source_url", ""),
                "rest_status": compiled.get("rest_allowed_status", "unknown"),
                "tags_status": source.get("tags_status", "unknown"),
                "tags": "|".join(source.get("tags") or []),
                "taxonomy_key": classification.get("taxonomy_key", ""),
                "classification_rationale": classification.get("rationale", ""),
                "classification_evidence_urls": "|".join(classification.get("evidence_urls") or []),
                "unknown_fields": "|".join(source.get("unknown_fields") or []),
            }
            writer.writerow(row)


def main() -> None:
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    resources = rd.load_resources(RESOURCES_PATH)
    if resources["version"] != "REAL-DS-CS/2026-10-31.7-review":
        raise AssertionError(resources["version"])
    matrix = build_matrix(resources)
    road_anchors = matrix.get("node_anchors") or {}
    for node in resources["nodes"]:
        if node["code"] in road_anchors:
            node["road_anchor"] = dict(road_anchors[node["code"]])
    snapshot = rd.compile_snapshot(resources, matrix, on_date=SOURCE_DATE)
    preview = rd.catalog_records(snapshot)
    attractions = [node["code"] for node in resources["nodes"] if node.get("kind") != rd.START_NODE_KIND]
    search_input = rd.search_input_from_snapshot(
        snapshot,
        codes=attractions,
        date=SOURCE_DATE,
        origin_id=ORIGIN,
    )
    save_json(SNAPSHOT_PATH, snapshot)
    save_json(PREVIEW_PATH, preview)
    save_json(SEARCH_INPUT_PATH, search_input)
    build_source_table(resources, snapshot, matrix)

    date_rows = []
    for date_value in DATE_CASES:
        compiled = rd.compile_snapshot(resources, matrix, on_date=date_value)
        bridged = rd.search_input_from_snapshot(
            compiled,
            codes=attractions,
            date=date_value,
            origin_id=ORIGIN,
        )
        compiled_by_code = {node["code"]: node for node in compiled["nodes"]}
        reservation_needed = sorted(
            code for code in bridged["searchable_ids"]
            if compiled_by_code[code].get("requires_reservation") is True
            or compiled_by_code[code].get("requires_reservation_status") == "unknown"
        )
        date_rows.append({
            "date": date_value,
            "weekday_iso": __import__("datetime").date.fromisoformat(date_value).isoweekday(),
            "searchable_count": len(bridged["searchable_ids"]),
            "searchable_codes": bridged["searchable_ids"],
            "pending_window_codes": sorted(
                code for code, node in compiled_by_code.items()
                if node.get("open_window_status") == "pending_source"
            ),
            "self_drive_excluded_codes": sorted(
                item["code"] for item in bridged["excluded"]
                if item["code"] in (EXCLUDED_DRIVE_CODE,)
            ),
            "closed_conflicts": [
                block for _node_id, block in bridged["node_blocks"]
                if block["code"] == "CLOSED_ON_DATE"
            ],
            "reservation_confirmation_required_codes": reservation_needed,
            "excluded_reasons": bridged["excluded"],
        })
    date_payload = {
        "version": resources["version"],
        "compiled_from_same_candidate_and_matrix": True,
        "date_checks": date_rows,
    }
    save_json(DATE_CHECKS_PATH, date_payload)

    raw_by_code = {node["code"]: node for node in resources["nodes"]}
    regular_codes = sorted(
        code for code, node in raw_by_code.items()
        if (node.get("window") or {}).get("schedule_scope") in {"weekly_regular", "daily_regular"}
        and node.get("kind") != rd.START_NODE_KIND
    )
    limited_codes = sorted(
        code for code, node in raw_by_code.items()
        if node.get("kind") != rd.START_NODE_KIND
        and (node.get("window") or {}).get("weekday_windows")
        and (node.get("window") or {}).get("schedule_scope") not in {"weekly_regular", "daily_regular"}
        and any(rule.get("start_date") or rule.get("end_date") for rule in (node.get("window") or {}).get("weekday_windows", []))
    )
    position_codes = sorted(
        node["code"] for node in resources["nodes"]
        if node.get("kind") != rd.START_NODE_KIND and (node.get("position") or {}).get("status") == "known"
    )
    weekend_count = next(row["searchable_count"] for row in date_rows if row["date"] == SOURCE_DATE)
    reservation_count = len(next(row["reservation_confirmation_required_codes"] for row in date_rows if row["date"] == SOURCE_DATE))
    stats = {
        "version": resources["version"],
        "source_date": SOURCE_DATE,
        "directory_attraction_count": len(attractions),
        "with_source_backed_position_count": len(position_codes),
        "with_source_backed_position_codes": position_codes,
        "self_drive_matrix_anchor_count_including_origin": len(matrix["nodes"]),
        "self_drive_matrix_attraction_anchor_count": sum(1 for code in matrix["nodes"] if code != ORIGIN),
        "self_drive_excluded_codes": [EXCLUDED_DRIVE_CODE],
        "recurring_normal_schedule_codes": regular_codes,
        "finite_date_or_limited_window_codes": limited_codes,
        "field_calculable_count_on_source_date": weekend_count,
        "field_calculable_codes_on_source_date": next(row["searchable_codes"] for row in date_rows if row["date"] == SOURCE_DATE),
        "reservation_confirmation_required_count_on_source_date": reservation_count,
        "reservation_confirmation_required_codes_on_source_date": next(row["reservation_confirmation_required_codes"] for row in date_rows if row["date"] == SOURCE_DATE),
        "remaining_unavailable_on_source_date": next(row["excluded_reasons"] for row in date_rows if row["date"] == SOURCE_DATE),
        "counts_by_date": [{key: row[key] for key in ("date", "weekday_iso", "searchable_count", "pending_window_codes", "closed_conflicts", "reservation_confirmation_required_codes")} for row in date_rows],
        "matrix_denominator": len(matrix["nodes"]) * (len(matrix["nodes"]) - 1),
        "matrix_known_direction_count": len(matrix["pairs"]),
        "matrix_unknown_direction_count": len(matrix["unknown_pairs"]),
        "matrix_anchor_failures": [],
        "matrix_new_anchor": matrix["node_anchors"][NEW_CODE],
    }
    save_json(STATS_PATH, stats)

    old_pairs_kept = len([row for row in matrix["pairs"] if row["source_date"] == "2026-10-30"])
    new_pairs_added = len([row for row in matrix["pairs"] if row["source_date"] == SOURCE_DATE])
    lines = [
        "# v7 本地 OSRM dry-run",
        "",
        f"- 候选版本：`{resources['version']}`；编译日期：`{SOURCE_DATE}`。",
        f"- 景点名录：{len(attractions)}；有来源坐标：{len(position_codes)}；自驾可规划（本日）：{weekend_count}。",
        f"- 正常重复周档/每日档来源成员：{', '.join(regular_codes)}。",
        f"- 有限日期窗成员：{', '.join(limited_codes) or '无'}。CS-REAL-01仅保留2026-10-10至2026-11-08活动边界。",
        f"- CS-REAL-29仍保留景点身份和来源，但因车辆另预约与岛屿实体参考点不符合本系统单一自驾契约，不进入自驾矩阵或规划成员。",
        f"- 自驾矩阵道路锚点含起点 {len(matrix['nodes'])} 个，分母 `{len(matrix['nodes'])}×{len(matrix['nodes']) - 1}={len(matrix['nodes']) * (len(matrix['nodes']) - 1)}`；已知方向 {len(matrix['pairs'])}，明确缺失方向 {len(matrix['unknown_pairs'])}。",
        f"- 保留v6原始方向 {old_pairs_kept} 条（source_date=2026-10-30），新节点双向查询 {new_pairs_added} 条（source_date={SOURCE_DATE}）；未重算旧方向。",
        f"- CS-REAL-31 WGS84 `{raw_by_code[NEW_CODE]['position']['lon']},{raw_by_code[NEW_CODE]['position']['lat']}`；OSRM吸附 `{stats['matrix_new_anchor']['lon']},{stats['matrix_new_anchor']['lat']}`，偏差 {stats['matrix_new_anchor']['snap_distance_m']}m，路名 `{stats['matrix_new_anchor']['road_name']}`。",
        "- 距离/时间原始值与向上取整值分列保存；没有直线或固定速度补值。锚点只表示OSRM道路参考，不宣称为认证停车入口。",
        "",
        "## 指定日期",
        "",
        "| 日期 | ISO星期 | 搜索成员 | 停止入园/闭馆冲突 |",
        "| --- | ---: | ---: | --- |",
    ]
    for row in date_rows:
        closed = ", ".join(item["node_id"] for item in row["closed_conflicts"]) or "无明确闭馆"
        lines.append(f"| {row['date']} | {row['weekday_iso']} | {row['searchable_count']} | {closed} |")
    lines.extend([
        "",
        "2026-11-15为CS-REAL-01活动期外：该节点保持pending_source且不套用10月活动时窗。2026-11-02周一对有周一闭馆来源的场馆返回闭馆冲突；每日开放或周三至周一开放的馆按其自身来源规则判断。",
        "",
        "节假日和临时公告仅保留在各节点来源边界中；本次日期均按其具体公告/常态周档编译，不把特殊安排推广到其它日期。",
    ])
    DRY_RUN_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(json.dumps({
        "version": resources["version"],
        "matrix_nodes": len(matrix["nodes"]),
        "matrix_expected": len(matrix["nodes"]) * (len(matrix["nodes"]) - 1),
        "matrix_known": len(matrix["pairs"]),
        "matrix_unknown": len(matrix["unknown_pairs"]),
        "field_calculable_by_date": {row["date"]: row["searchable_count"] for row in date_rows},
        "reservation_confirmation_count_on_source_date": reservation_count,
        "files": [str(path) for path in (
            MATRIX_PATH, MATRIX_CSV_PATH, SNAPSHOT_PATH, PREVIEW_PATH, SEARCH_INPUT_PATH,
            SOURCE_TABLE_PATH, STATS_PATH, DATE_CHECKS_PATH, DRY_RUN_PATH,
        )],
    }, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
