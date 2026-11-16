"""T1 独立验收缺陷复现探针。

对 docs/派发/T1-验收修正.md 列出的六类缺陷逐条通过公开入口调用，
如实打印观察到的结果（异常、输入错误码、判定、时间线与冲突码）。

脚本本身不判断通过与否，只输出事实；修正前后各运行一次留作对照证据。

用法（项目根目录）：
    .venv\\Scripts\\python.exe tools\\probe_t1_defects.py
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import fixtures as F  # noqa: E402
from tripcalc import (  # noqa: E402
    CurrentActivity,
    Duration,
    Interval,
    LegSnapshot,
    Money,
    Payment,
    VisitRecord,
    calculate,
)


def show(case_id: str, title: str, request) -> None:
    print(f"[{case_id}] {title}")
    try:
        result = calculate(request)
    except Exception as exc:  # noqa: BLE001 - 探针需要如实记录任何异常
        print(f"  抛出异常: {type(exc).__name__}: {exc}")
        print()
        return

    if result.errors:
        print(f"  输入错误码: {[error.code for error in result.errors]}")
        print(f"  错误详情  : {[(e.code, e.detail) for e in result.errors][:5]}")
        print()
        return

    print(
        f"  判定: 可完整核算={result.fully_calculable} 时间轴可行={result.timeline_feasible} "
        f"未来硬约束={result.future_hard_constraints_passed} 预算={result.budget_passed} "
        f"正式通过={result.formally_passed} 仅返程可用={result.return_only_eligible}"
    )
    print(f"  结束时刻={result.finish_sod} 冲突={[conflict.code for conflict in result.conflicts]}")
    print(
        "  时间线="
        + str(
            [
                (
                    segment.kind,
                    segment.start_sod,
                    segment.end_sod,
                    segment.node_id or f"{segment.from_node_id}->{segment.to_node_id}",
                )
                for segment in result.segments
            ]
        )
    )
    print()


def main() -> int:
    print("=" * 78)
    print("T1 缺陷复现探针（数据全部为合成测试数据 SYN-DS-T0/1.0.0）")
    print("=" * 78)
    print()

    print("--- 缺陷 1：非法 ID 类型导致公开入口异常 ---")
    show("D1a", "initial 模式 order=([],)", dataclasses.replace(F.initial_request(rests=()), order=([],)))
    show("D1b", "initial 模式 origin_id=[]", dataclasses.replace(F.initial_request(rests=()), origin_id=[]))
    show(
        "D1c",
        "initial 模式 candidate_ids=([],)",
        dataclasses.replace(F.initial_request(rests=()), candidate_ids=([],)),
    )
    show(
        "D1d",
        "initial 模式 must_visit_ids=([],)",
        dataclasses.replace(F.initial_request(rests=()), must_visit_ids=([],)),
    )
    show(
        "D1e",
        "remaining 模式 current_location_id=[]",
        dataclasses.replace(
            F.remaining_request(order=(), current_sod=32400, current_location_id="SYN-O0"),
            execution=dataclasses.replace(
                F.remaining_request(order=(), current_sod=32400, current_location_id="SYN-O0").execution,
                current_location_id=[],
            ),
        ),
    )
    show(
        "D1f",
        "VisitRecord([])",
        F.remaining_request(order=(), current_sod=32400, current_location_id="SYN-O0", visits=(VisitRecord([]),)),
    )
    show(
        "D1g",
        "Payment([], Money.known(1))",
        F.remaining_request(
            order=(),
            current_sod=32400,
            current_location_id="SYN-O0",
            payments=(Payment([], Money.known(1)),),
        ),
    )
    show(
        "D1h",
        "路段端点 from_node_id=[]",
        F.initial_request(
            rests=(),
            legs=F.base_dataset().legs + (LegSnapshot([], "SYN-A", 100),),
        ),
    )
    show(
        "D1i",
        "CurrentActivity([], 39600, 46800)",
        F.remaining_request(
            order=(),
            current_sod=41400,
            current_location_id="SYN-O0",
            current_activity=CurrentActivity([], 39600, 46800),
        ),
    )

    print("--- 缺陷 2：执行事实与当前活动矛盾 ---")
    show(
        "D2a",
        "当前活动实际开始 39600，记录里实际开始 39000（两个不同开始）",
        F.remaining_request(
            order=(),
            current_sod=41400,
            current_location_id="SYN-A",
            visits=(VisitRecord("SYN-A", arrive_sod=39000, visit_start_sod=39000),),
            current_activity=CurrentActivity("SYN-A", 39600, 46800),
            must_visit=("SYN-A",),
        ),
    )
    show(
        "D2b",
        "仍在游览却已有实际离开 leave_sod=41000、result=None",
        F.remaining_request(
            order=(),
            current_sod=41400,
            current_location_id="SYN-A",
            visits=(VisitRecord("SYN-A", arrive_sod=39600, visit_start_sod=39600, leave_sod=41000),),
            current_activity=CurrentActivity("SYN-A", 39600, 46800),
            must_visit=("SYN-A",),
        ),
    )
    show(
        "D2c",
        "当前 50000，却记录实际到达 51000、开始 52000、离开 53000、completed",
        F.remaining_request(
            order=(),
            current_sod=50000,
            current_location_id="SYN-A",
            visits=(
                VisitRecord(
                    "SYN-A",
                    arrive_sod=51000,
                    visit_start_sod=52000,
                    leave_sod=53000,
                    result="completed",
                ),
            ),
            must_visit=("SYN-A",),
        ),
    )

    print("--- 缺陷 3：起点冒充已完成景点 ---")
    show(
        "D3a",
        "当前在起点，visits=(VisitRecord('SYN-O0', result='completed'),)",
        F.remaining_request(
            order=(),
            current_sod=32400,
            current_location_id="SYN-O0",
            visits=(VisitRecord("SYN-O0", result="completed"),),
        ),
    )
    show(
        "D3b",
        "当前活动指向起点 CurrentActivity('SYN-O0', 39600, 46800)",
        F.remaining_request(
            order=(),
            current_sod=41400,
            current_location_id="SYN-O0",
            current_activity=CurrentActivity("SYN-O0", 39600, 46800),
        ),
    )
    show(
        "D3c",
        "给起点造门票 Payment('SYN-O0', Money.known(100))",
        F.remaining_request(
            order=(),
            current_sod=32400,
            current_location_id="SYN-O0",
            payments=(Payment("SYN-O0", Money.known(100)),),
        ),
    )

    print("--- 缺陷 4：完成/错过休息事实未保持一致 ---")
    show(
        "D4a",
        "rests_done=(Interval(-10, 100),)",
        F.remaining_request(
            order=(), current_sod=32400, current_location_id="SYN-O0", rests_done=(Interval(-10, 100),)
        ),
    )
    show(
        "D4b",
        "rests_missed=(Interval(-10, 100),)",
        F.remaining_request(
            order=(), current_sod=32400, current_location_id="SYN-O0", rests_missed=(Interval(-10, 100),)
        ),
    )
    show(
        "D4c",
        "当前 50000，把未来的 [51000,52000) 标为已完成并同时列为固定休息",
        F.remaining_request(
            order=(),
            current_sod=50000,
            current_location_id="SYN-O0",
            rests_done=(Interval(51000, 52000),),
            rests=(Interval(51000, 52000),),
        ),
    )
    show(
        "D4d",
        "同一 [43200,46800) 同时放入 done 与 missed",
        F.remaining_request(
            order=(),
            current_sod=50400,
            current_location_id="SYN-O0",
            rests_done=(Interval(43200, 46800),),
            rests_missed=(Interval(43200, 46800),),
        ),
    )
    show(
        "D4e",
        "missed 内两个重叠区间",
        F.remaining_request(
            order=(),
            current_sod=50400,
            current_location_id="SYN-O0",
            rests_missed=(Interval(43200, 46800), Interval(45000, 48000)),
        ),
    )
    show(
        "D4f",
        "done 内重复同一区间",
        F.remaining_request(
            order=(),
            current_sod=50400,
            current_location_id="SYN-O0",
            rests_done=(Interval(43200, 46800), Interval(43200, 46800)),
        ),
    )

    print("--- 缺陷 5：乱序开放窗口漏掉最早解 ---")
    attraction = F.make_node(
        "SYN-A",
        windows=((46800, 61200), (32400, 43200)),
        duration=Duration.known(3600),
        ticket=Money.free(),
    )
    nodes, legs = F.simple_world(attraction, leg_in=900, leg_out=900)
    show(
        "D5",
        "窗口按 ((46800,61200),(32400,43200)) 给出；出发 31500，截止 39600",
        F.initial_request(
            order=("SYN-A",),
            candidates=("SYN-A",),
            must_visit=(),
            rests=(),
            depart_sod=31500,
            deadline_sod=39600,
            budget_cents=0,
            nodes=nodes,
            legs=legs,
        ),
    )

    print("--- 缺陷 6：当前固定游览的未来开放边界 ---")
    show(
        "D6a",
        "A 实际 11:00 开始、当前 11:30、预计 18:00 离开，A 17:30 关闭，当天截止 21:00",
        F.remaining_request(
            order=(),
            current_sod=41400,
            current_location_id="SYN-A",
            visits=(VisitRecord("SYN-A", arrive_sod=39600, visit_start_sod=39600),),
            current_activity=CurrentActivity("SYN-A", 39600, 64800),
            must_visit=("SYN-A",),
            deadline_sod=75600,
        ),
    )
    show(
        "D6b",
        "对照：预计 13:00 离开（合法）",
        F.remaining_request(
            order=(),
            current_sod=41400,
            current_location_id="SYN-A",
            visits=(VisitRecord("SYN-A", arrive_sod=39600, visit_start_sod=39600),),
            current_activity=CurrentActivity("SYN-A", 39600, 46800),
            must_visit=("SYN-A",),
            deadline_sod=75600,
        ),
    )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
