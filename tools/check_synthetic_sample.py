"""T0 合成边界样例校验脚本。

校验对象：data/synthetic/SYN-DS-T0-v1.json

本脚本只做**数据完整性与一致性校验**，不实现任何核算业务规则：
- 不做休息插入搜索、不做开放窗口/时限判定、不做硬约束求解；
- 手算部分只对文档中已写明的分段秒数做一次加法复核（见 HAND_CALC_CASES），
  用于确认文档算式自身自洽，不生成任何新结论。

用法（项目根目录）：
    .venv\\Scripts\\python.exe tools\\check_synthetic_sample.py
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

DATASET = Path(__file__).resolve().parent.parent / "data" / "synthetic" / "SYN-DS-T0-v1.json"

EXPECTED_NODE_COUNT = 6
EXPECTED_ORIGIN_COUNT = 1
EXPECTED_ATTRACTION_COUNT = 5
EXPECTED_TRANSPORT_COUNT = 30
SYNTHETIC_SOURCE = "project-self-built-test-data"
NODE_ID_RE = re.compile(r"^SYN-[A-Z0-9]+$")

# 真实景区名称黑名单：用于确认合成节点没有冒用真实资料。
BLOCKED_REAL_NAMES = [
    "岳麓山", "橘子洲", "湖南省博物馆", "世界之窗", "太平街", "烈士公园",
    "梅溪湖", "洋湖", "石燕湖", "靖港", "铜官窑", "大围山", "浏阳",
    "天心阁", "开福寺", "杜甫江阁", "谢子龙", "李自健", "马栏山", "月湖",
]

# 文档 docs/实施/合成样例与独立手算.md 中写明的分段秒数（文档为唯一权威来源）。
# 这里只复算加法，不判断业务规则是否成立。
HAND_CALC_CASES = [
    {
        "case_id": "HC-1 正常闭环 O0->A->B->O0",
        "start_sod": 35100,  # 09:45
        "segments": [
            ("drive", "SYN-O0->SYN-A", 900),
            ("visit", "SYN-A", 7200),
            ("rest", "SYN-A", 3600),
            ("drive", "SYN-A->SYN-B", 600),
            ("visit", "SYN-B", 5400),
            ("drive", "SYN-B->SYN-O0", 1140),
        ],
        "expected_end_sod": 53940,  # 14:59
        "ticket_terms_cents": [3000, 0],
        "expected_ticket_total_cents": 3000,
        "budget_cents": 5000,
        "deadline_sod": 64800,  # 18:00
        "expected_visit_segment_count": 2,
    },
    {
        "case_id": "HC-2 A02 休息不可拆游览（单景点 SYN-A）",
        "start_sod": 41400,  # 11:30 到达
        "segments": [
            ("wait", "SYN-A", 1800),
            ("rest", "SYN-A", 3600),
            ("visit", "SYN-A", 7200),
        ],
        "expected_end_sod": 54000,  # 15:00
        "ticket_terms_cents": [3000],
        "expected_ticket_total_cents": 3000,
        "budget_cents": 5000,
        "deadline_sod": 64800,
        "expected_visit_segment_count": 1,
    },
    {
        "case_id": "HC-3 A07 预约未确认 O0->A->D->O0",
        "start_sod": 35100,  # 09:45
        "segments": [
            ("drive", "SYN-O0->SYN-A", 900),
            ("visit", "SYN-A", 7200),
            ("drive", "SYN-A->SYN-D", 1080),
            ("visit", "SYN-D", 3600),
            ("drive", "SYN-D->SYN-O0", 1800),
        ],
        "expected_end_sod": 49680,  # 13:48
        "ticket_terms_cents": [3000, 2000],
        "expected_ticket_total_cents": 5000,
        "budget_cents": 5000,  # 恰好等于预算：不超过即通过
        "deadline_sod": 64800,
        "expected_visit_segment_count": 2,
    },
    {
        "case_id": "HC-4 A03 已付超预算仅返程（在 SYN-E 起返）",
        "start_sod": 57600,  # 16:00 从 SYN-E 出发
        "segments": [
            ("drive", "SYN-E->SYN-O0", 1980),
        ],
        "expected_end_sod": 59580,  # 16:33
        "ticket_terms_cents": [4500, 5000, 2500],  # 实际已付：SYN-C / SYN-E / SYN-D
        "expected_ticket_total_cents": 12000,
        "budget_cents": 10000,
        "deadline_sod": 64800,
        "expected_visit_segment_count": 0,
        "expected_over_budget_cents": 2000,
    },
]


class Checker:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.notes: list[str] = []

    def check(self, condition: bool, message: str) -> bool:
        if not condition:
            self.failures.append(message)
        return condition

    def note(self, message: str) -> None:
        self.notes.append(message)


def validate_dataset_shape(data: dict, c: Checker) -> None:
    c.check(data.get("synthetic") is True, "dataset.synthetic 必须为 true")
    c.check(
        data.get("data_source") == SYNTHETIC_SOURCE,
        f"dataset.data_source 必须为 {SYNTHETIC_SOURCE}",
    )
    c.check(bool(data.get("dataset_id")), "dataset.dataset_id 缺失")
    c.check(bool(data.get("dataset_version")), "dataset.dataset_version 缺失")
    c.check(bool(data.get("created_at")), "dataset.created_at 缺失")
    c.check(bool(data.get("source_statement")), "dataset.source_statement 缺失")
    c.check(bool(data.get("usage_boundary")), "dataset.usage_boundary 缺失")
    units = data.get("unit_rules", {})
    for key in ("money", "duration", "time_of_day", "interval_convention"):
        c.check(bool(units.get(key)), f"unit_rules.{key} 缺失")


def validate_nodes(data: dict, c: Checker) -> dict[str, dict]:
    nodes = data.get("nodes", [])
    c.check(len(nodes) == EXPECTED_NODE_COUNT, f"节点数必须为 {EXPECTED_NODE_COUNT}，实际 {len(nodes)}")

    origins = [n for n in nodes if n.get("kind") == "origin"]
    attractions = [n for n in nodes if n.get("kind") == "attraction"]
    c.check(len(origins) == EXPECTED_ORIGIN_COUNT, f"起点数必须为 {EXPECTED_ORIGIN_COUNT}，实际 {len(origins)}")
    c.check(
        len(attractions) == EXPECTED_ATTRACTION_COUNT,
        f"景点数必须为 {EXPECTED_ATTRACTION_COUNT}，实际 {len(attractions)}",
    )

    by_id: dict[str, dict] = {}
    for node in nodes:
        nid = node.get("node_id", "")
        c.check(bool(NODE_ID_RE.match(nid)), f"node_id 不符合 SYN-* 命名：{nid!r}")
        c.check(nid not in by_id, f"node_id 重复：{nid}")
        by_id[nid] = node

        name = node.get("name", "")
        c.check(name.startswith("合成"), f"{nid} 名称未带合成标识：{name!r}")
        for blocked in BLOCKED_REAL_NAMES:
            c.check(blocked not in name, f"{nid} 名称疑似冒用真实景区名称：{name!r} 命中 {blocked!r}")

        c.check(node.get("synthetic") is True, f"{nid} synthetic 必须为 true")
        c.check(
            node.get("data_source") == SYNTHETIC_SOURCE,
            f"{nid} data_source 必须为 {SYNTHETIC_SOURCE}",
        )
        c.check(bool(node.get("data_version")), f"{nid} data_version 缺失")
        c.check(isinstance(node.get("enabled"), bool), f"{nid} enabled 必须是布尔")
        c.check(isinstance(node.get("tags"), list), f"{nid} tags 必须是列表")
        c.check(isinstance(node.get("requires_reservation"), bool), f"{nid} requires_reservation 必须是布尔")
        c.check(isinstance(node.get("rest_allowed"), bool), f"{nid} rest_allowed 必须是布尔")
        c.check("synthetic_grid" in node, f"{nid} 缺少 synthetic_grid")

        # 票价三态
        price_status = node.get("ticket_price_status")
        price = node.get("ticket_price_cents")
        c.check(
            price_status in {"known", "unknown", "not_applicable"},
            f"{nid} ticket_price_status 非法：{price_status!r}",
        )
        if price_status == "known":
            c.check(
                isinstance(price, int) and not isinstance(price, bool) and price >= 0,
                f"{nid} 已知票价必须是 >= 0 的整数分，实际 {price!r}",
            )
        else:
            c.check(price is None, f"{nid} 非 known 票价必须为 null，实际 {price!r}")

        # 游览时长三态
        dur_status = node.get("visit_duration_status")
        dur = node.get("visit_duration_seconds")
        c.check(
            dur_status in {"known", "unknown", "not_applicable"},
            f"{nid} visit_duration_status 非法：{dur_status!r}",
        )
        if dur_status == "known":
            c.check(
                isinstance(dur, int) and not isinstance(dur, bool) and dur > 0,
                f"{nid} 已知游览时长必须是 > 0 的整数秒，实际 {dur!r}",
            )
        else:
            c.check(dur is None, f"{nid} 非 known 游览时长必须为 null，实际 {dur!r}")

        # 开放窗口
        ow_status = node.get("open_window_status")
        ow = node.get("open_window")
        c.check(ow_status in {"known", "not_applicable"}, f"{nid} open_window_status 非法：{ow_status!r}")
        if ow_status == "known":
            c.check(isinstance(ow, dict), f"{nid} open_window 必须是对象")
            if isinstance(ow, dict):
                start, end = ow.get("open_start_sod"), ow.get("open_end_sod")
                c.check(
                    isinstance(start, int) and not isinstance(start, bool),
                    f"{nid} open_start_sod 必须是整数秒",
                )
                c.check(
                    isinstance(end, int) and not isinstance(end, bool),
                    f"{nid} open_end_sod 必须是整数秒",
                )
                if isinstance(start, int) and isinstance(end, int):
                    c.check(0 <= start < end < 86400, f"{nid} 开放窗口区间非法：[{start}, {end})")
                    display = ow.get("display")
                    expected_display = f"{start // 3600:02d}:{start % 3600 // 60:02d}-{end // 3600:02d}:{end % 3600 // 60:02d}"
                    c.check(
                        display == expected_display,
                        f"{nid} display {display!r} 与整数秒 {expected_display!r} 不一致",
                    )
                c.check(isinstance(ow.get("closed_weekdays"), list), f"{nid} closed_weekdays 必须是列表")
        else:
            c.check(ow is None, f"{nid} 非 known 开放窗口必须为 null")

    return by_id


def validate_transport(data: dict, by_id: dict[str, dict], c: Checker) -> set[tuple[str, str]]:
    records = data.get("transport", [])
    c.check(
        len(records) == EXPECTED_TRANSPORT_COUNT,
        f"有向交通记录数必须为 {EXPECTED_TRANSPORT_COUNT}，实际 {len(records)}",
    )

    seen: set[tuple[str, str]] = set()
    durations: dict[tuple[str, str], int] = {}
    for rec in records:
        src, dst = rec.get("from_node_id"), rec.get("to_node_id")
        c.check(src in by_id, f"交通记录起点引用无效：{src!r}")
        c.check(dst in by_id, f"交通记录终点引用无效：{dst!r}")
        c.check(src != dst, f"交通记录不得自环：{src} -> {dst}")
        key = (src, dst)
        c.check(key not in seen, f"有向路段重复：{src} -> {dst}")
        seen.add(key)
        secs = rec.get("duration_seconds")
        c.check(
            isinstance(secs, int) and not isinstance(secs, bool) and secs > 0,
            f"{src} -> {dst} 耗时必须是 > 0 的整数秒，实际 {secs!r}",
        )
        if isinstance(secs, int):
            durations[key] = secs
        c.check(rec.get("synthetic") is True, f"{src} -> {dst} synthetic 必须为 true")
        c.check(
            rec.get("data_source") == SYNTHETIC_SOURCE,
            f"{src} -> {dst} data_source 必须为 {SYNTHETIC_SOURCE}",
        )
        c.check(bool(rec.get("data_version")), f"{src} -> {dst} data_version 缺失")

    # 完整性：必须是 6 节点全部有序非自身对，一一对应
    node_ids = sorted(by_id)
    expected = {(u, v) for u in node_ids for v in node_ids if u != v}
    c.check(
        seen == expected,
        f"有向边集合与全部有序非自身对不一致：缺少 {sorted(expected - seen)}，多出 {sorted(seen - expected)}",
    )

    # 双向分别显式提供
    missing_reverse = [k for k in seen if (k[1], k[0]) not in seen]
    c.check(not missing_reverse, f"缺少反向路段：{missing_reverse}")

    # 正反耗时分别显式给出，至少一对不相等
    unordered: dict[tuple[str, str], list[int]] = {}
    for (u, v), secs in durations.items():
        pair = tuple(sorted((u, v)))
        unordered.setdefault(pair, []).append(secs)
    equal_pairs = [p for p, s in unordered.items() if len(s) == 2 and s[0] == s[1]]
    unequal_pairs = [p for p, s in unordered.items() if len(s) == 2 and s[0] != s[1]]
    c.check(len(unordered) == 15, f"无序节点对数应为 15，实际 {len(unordered)}")
    c.check(bool(unequal_pairs), "至少需要一对正反耗时不相等")
    c.note(f"正反耗时不相等的无序节点对：{len(unequal_pairs)} 对")
    c.note(f"正反耗时恰好相等的无序节点对：{len(equal_pairs)} 对 -> {['+'.join(p) for p in sorted(equal_pairs)]}")
    return seen


def validate_zero_vs_unknown(by_id: dict[str, dict], c: Checker) -> None:
    genuine_zero = [
        nid
        for nid, n in by_id.items()
        if n.get("ticket_price_status") == "known" and n.get("ticket_price_cents") == 0
    ]
    c.check(bool(genuine_zero), "至少需要一个已确认免费的零票价节点（known + 0）")
    c.note(f"已确认免费（known + 0 分）节点：{genuine_zero}")
    c.note(
        "未知票价（unknown + null）在基础数据中刻意不出现，由 FIX-UNKNOWN-TICKET-PRICE 构造，"
        "以证明 0 与未知不是同一状态"
    )


def apply_fixtures(data: dict, by_id: dict[str, dict], edges: set[tuple[str, str]], c: Checker) -> None:
    fixtures = data.get("boundary_fixtures", [])
    c.check(len(fixtures) >= 2, "至少需要 2 个边界夹具")

    by_fixture_id = {f.get("fixture_id"): f for f in fixtures}

    # 夹具 1：缺少反向路段
    fix_missing = by_fixture_id.get("FIX-MISSING-REVERSE-TRANSPORT")
    if c.check(fix_missing is not None, "缺少夹具 FIX-MISSING-REVERSE-TRANSPORT"):
        key = (fix_missing["from_node_id"], fix_missing["to_node_id"])
        c.check(key in edges, f"夹具要求移除的路段在基础数据中不存在：{key}")
        removed_edges = edges - {key}
        opposite = (key[1], key[0])
        exp = fix_missing.get("expected_after_apply", {})
        c.check(
            len(removed_edges) == exp.get("transport_count"),
            f"移除后边数应为 {exp.get('transport_count')}，实际 {len(removed_edges)}",
        )
        c.check(key not in removed_edges, "移除后该有向路段仍存在")
        c.check(opposite in removed_edges, f"反向路段 {opposite} 应仍然存在")
        c.note(f"FIX-MISSING-REVERSE-TRANSPORT：移除 {key} 后边数 {len(removed_edges)}，反向 {opposite} 保留")

    # 夹具 2：未知票价，与真实零票价区分
    fix_unknown = by_fixture_id.get("FIX-UNKNOWN-TICKET-PRICE")
    if c.check(fix_unknown is not None, "缺少夹具 FIX-UNKNOWN-TICKET-PRICE"):
        nid = fix_unknown["node_id"]
        c.check(nid in by_id, f"夹具引用的节点不存在：{nid}")
        override = fix_unknown.get("override", {})
        patched = dict(by_id[nid])
        patched.update(override)
        c.check(patched.get("ticket_price_status") == "unknown", "夹具应把票价状态改为 unknown")
        c.check(patched.get("ticket_price_cents") is None, "夹具应把票价金额置为 null")
        zero_node = fix_unknown.get("expected_after_apply", {}).get("genuine_zero_node")
        c.check(zero_node in by_id, f"夹具声明的零票价节点不存在：{zero_node!r}")
        if zero_node in by_id:
            c.check(
                by_id[zero_node].get("ticket_price_status") == "known"
                and by_id[zero_node].get("ticket_price_cents") == 0,
                f"{zero_node} 应保持 known + 0 分",
            )
        c.check(
            (patched.get("ticket_price_status"), patched.get("ticket_price_cents"))
            != (by_id[zero_node].get("ticket_price_status"), by_id[zero_node].get("ticket_price_cents")),
            "未知票价与确认免费必须可区分，当前两者状态相同",
        )
        c.note(
            f"FIX-UNKNOWN-TICKET-PRICE：{nid} -> unknown/null，"
            f"{zero_node} 保持 known/0，两者状态不同"
        )


def recheck_hand_calc_arithmetic(c: Checker) -> list[dict]:
    """只对文档写明的分段秒数做加法复核，不实现任何业务规则。"""
    results = []
    for case in HAND_CALC_CASES:
        total = sum(seg[2] for seg in case["segments"])
        end = case["start_sod"] + total
        visit_segments = [seg for seg in case["segments"] if seg[0] == "visit"]
        visit_count = len(visit_segments)
        ticket_total = sum(case["ticket_terms_cents"])
        over_budget = ticket_total - case["budget_cents"]

        c.check(
            end == case["expected_end_sod"],
            f"{case['case_id']}：分段秒数合计 {total}，推算结束 {end}，文档写明 {case['expected_end_sod']}",
        )
        c.check(
            ticket_total == case["expected_ticket_total_cents"],
            f"{case['case_id']}：门票项合计 {ticket_total}，文档写明 {case['expected_ticket_total_cents']}",
        )
        c.check(
            visit_count == case["expected_visit_segment_count"],
            f"{case['case_id']}：游览段数 {visit_count}，文档写明 {case['expected_visit_segment_count']}",
        )
        if "expected_over_budget_cents" in case:
            c.check(
                over_budget == case["expected_over_budget_cents"],
                f"{case['case_id']}：超预算 {over_budget}，文档写明 {case['expected_over_budget_cents']}",
            )

        results.append(
            {
                "case_id": case["case_id"],
                "start_sod": case["start_sod"],
                "segment_seconds_total": total,
                "computed_end_sod": end,
                "documented_end_sod": case["expected_end_sod"],
                "visit_segment_count": visit_count,
                "ticket_total_cents": ticket_total,
                "budget_cents": case["budget_cents"],
                "over_budget_cents": over_budget,
                "within_deadline": end <= case["deadline_sod"],
            }
        )
    return results


def main() -> int:
    c = Checker()
    if not DATASET.exists():
        print(f"FAIL: 找不到样例文件 {DATASET}")
        return 1

    raw = DATASET.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"FAIL: 样例 JSON 解析失败：{exc}")
        return 1

    validate_dataset_shape(data, c)
    by_id = validate_nodes(data, c)
    edges = validate_transport(data, by_id, c)
    validate_zero_vs_unknown(by_id, c)
    apply_fixtures(data, by_id, edges, c)
    hand_calc = recheck_hand_calc_arithmetic(c)

    report = {
        "check": "T0 synthetic sample validation",
        "dataset_path": str(DATASET),
        "dataset_id": data.get("dataset_id"),
        "dataset_version": data.get("dataset_version"),
        "node_count": len(data.get("nodes", [])),
        "origin_count": len([n for n in data.get("nodes", []) if n.get("kind") == "origin"]),
        "attraction_count": len([n for n in data.get("nodes", []) if n.get("kind") == "attraction"]),
        "transport_count": len(data.get("transport", [])),
        "unique_directed_edges": len(edges),
        "hand_calc_arithmetic": hand_calc,
        "notes": c.notes,
        "failures": c.failures,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if c.failures:
        print(f"\nVERDICT: FAIL ({len(c.failures)} 项)")
        return 1
    print("\nVERDICT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
