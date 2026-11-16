"""T1 验收尾项复现探针：时间轴不可行时的时间汇总字段。

对同一批公开入口输入在修正前后各跑一次，如实打印观察到的判定与秒数汇总。
脚本本身不判断通过与否，只输出事实。

用法（项目根目录）：
    .venv\\Scripts\\python.exe tools\\probe_t1_summary.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import fixtures as F  # noqa: E402
from tripcalc import Duration, Interval, Money, calculate  # noqa: E402


def show(case_id: str, title: str, request) -> None:
    print(f"[{case_id}] {title}")
    result = calculate(request)
    print(f"  时间轴可行 = {result.timeline_feasible}   可完整核算 = {result.fully_calculable}")
    print(f"  finish_sod = {result.finish_sod}   return_sod = {result.return_sod}")
    print(
        "  汇总秒数: drive={} wait={} visit={} rest={}".format(
            result.total_drive_seconds,
            result.total_wait_seconds,
            result.total_visit_seconds,
            result.total_rest_seconds,
        )
    )
    print(f"  累计门票 = {result.cumulative_ticket_cents} 分（金额核算独立于时间失败）")
    print(f"  冲突 = {[conflict.code for conflict in result.conflicts]}")
    print(f"  诊断段数 = {len(result.segments)}")
    print()


def main() -> int:
    print("=" * 78)
    print("T1 尾项复现探针：时间轴不可行时的时间汇总（数据全部为合成测试数据）")
    print("=" * 78)
    print()

    # 1 休息无合法位置：起点与景点都不允许休息
    nodes, legs = F.simple_world(F.make_node("A", rest_allowed=False), origin_rest_allowed=False)
    show(
        "T1",
        "休息无合法位置（起点与景点都不允许休息）",
        F.initial_request(
            order=("A",),
            candidates=("A",),
            must_visit=(),
            rests=(Interval(43200, 46800, "午休"),),
            depart_sod=35100,
            deadline_sod=64800,
            budget_cents=0,
            nodes=nodes,
            legs=legs,
        ),
    )

    # 2 开放窗口放不进完整游览
    nodes, legs = F.simple_world(
        F.make_node("A", windows=((28800, 30600),), duration=Duration.known(3600), ticket=Money.free())
    )
    show(
        "T2",
        "开放窗口放不进完整游览（窗口 28800-30600，游览 3600 秒）",
        F.initial_request(
            order=("A",),
            candidates=("A",),
            must_visit=(),
            rests=(),
            depart_sod=28800,
            deadline_sod=64800,
            budget_cents=0,
            nodes=nodes,
            legs=legs,
        ),
    )

    # 3 缺有向路段
    dataset = F.dataset_with_fixture("FIX-MISSING-REVERSE-TRANSPORT")
    show(
        "T3",
        "缺有向路段 SYN-C -> SYN-A",
        F.initial_request(
            order=("SYN-C", "SYN-A"),
            candidates=("SYN-C", "SYN-A"),
            must_visit=(),
            rests=(),
            budget_cents=8000,
            nodes=dataset.nodes,
            legs=dataset.legs,
        ),
    )

    # 4 正常可行对照
    show("T4", "对照：正常可行闭环（T0 手算 HC-1）", F.initial_request())

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
