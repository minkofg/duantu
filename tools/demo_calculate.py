"""T1 统一核算公开入口演示。

用途：给编排助手一份可直接运行、逐段可核对的公开入口调用示例。
数据全部来自 T0 合成样例（SYN-DS-T0/1.0.0），不是真实景点资料。

用法（项目根目录）：
    .venv\\Scripts\\python.exe tools\\demo_calculate.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tripcalc import (  # noqa: E402
    CalcRequest,
    CurrentActivity,
    ExecutionSnapshot,
    HistoryDeviation,
    Interval,
    MODE_INITIAL,
    MODE_REMAINING,
    Money,
    Payment,
    VisitRecord,
    calculate,
    load_sample,
)

SAMPLE = ROOT / "data" / "synthetic" / "SYN-DS-T0-v1.json"


def hhmm(sod: int) -> str:
    return f"{sod // 3600:02d}:{sod % 3600 // 60:02d}"


def describe(segment) -> str:
    if segment.kind == "drive":
        label = f"{segment.from_node_id} -> {segment.to_node_id}"
    else:
        label = segment.node_id or ""
    mark = "（预测）" if segment.is_prediction else ""
    return (
        f"  {segment.kind:<14} {hhmm(segment.start_sod)}-{hhmm(segment.end_sod)} "
        f"{segment.end_sod - segment.start_sod:>6}s  {label}{mark}"
    )


def report(title: str, result) -> None:
    print("=" * 78)
    print(title)
    print("=" * 78)
    print(f"可完整核算           : {result.fully_calculable}")
    print(f"时间轴可行           : {result.timeline_feasible}")
    print(f"未来硬约束通过       : {result.future_hard_constraints_passed}")
    print(f"累计预算通过         : {result.budget_passed}")
    print(f"正式通过             : {result.formally_passed}")
    print(f"仅返程 / 仅返程可用  : {result.return_only} / {result.return_only_eligible}")
    print(
        "门票 已付/待付/累计  : "
        f"{result.paid_total_cents} / {result.future_due_total_cents} / {result.cumulative_ticket_cents} 分"
        f"（预算 {result.budget_cents} 分，超出 {result.budget_overrun_cents}）"
    )
    print(f"兴趣分               : {result.interest_score}")
    print(f"结束 / 截止          : {hhmm(result.finish_sod) if result.finish_sod else '-'} / {hhmm(result.deadline_sod)}")
    print("时间线：")
    for segment in result.segments:
        print(describe(segment))
    if result.conflicts:
        print("冲突：")
        for conflict in result.conflicts:
            print(f"  {conflict.code}: {conflict.message}")
    if result.deviations:
        print("偏差：")
        for deviation in result.deviations:
            print(f"  {deviation.code}: {deviation.message}")
    if result.errors:
        print("输入错误：")
        for error in result.errors:
            print(f"  {error.code}: {error.message}")
    print()


def main() -> int:
    sample = load_sample(SAMPLE)
    print(f"数据：{sample.dataset_id}/{sample.dataset_version}（合成测试数据）\n")

    # ---- 示例 1：初始模式正常闭环（T0 手算 HC-1）----
    initial = CalcRequest(
        request_id="DEMO-INITIAL",
        mode=MODE_INITIAL,
        date="2026-10-24",
        origin_id="SYN-O0",
        depart_sod=35100,  # 09:45
        deadline_sod=64800,  # 18:00
        budget_cents=5000,  # 50.00 元
        candidate_ids=("SYN-A", "SYN-B"),
        must_visit_ids=("SYN-A",),
        interest_tags=("历史", "自然"),
        confirmed_reservation_ids=(),
        rest_intervals=(Interval(43200, 46800, "午休"),),  # 12:00-13:00
        nodes=sample.nodes,
        legs=sample.legs,
        order=("SYN-A", "SYN-B"),
    )
    report("示例 1 初始模式：SYN-O0 -> SYN-A -> SYN-B -> SYN-O0（手算预期 14:59 结束）", calculate(initial))

    # ---- 示例 2：预约未确认（T0 手算 HC-3）----
    reserved = CalcRequest(
        request_id="DEMO-RESERVATION",
        mode=MODE_INITIAL,
        date="2026-10-24",
        origin_id="SYN-O0",
        depart_sod=35100,
        deadline_sod=64800,
        budget_cents=5000,
        candidate_ids=("SYN-A", "SYN-D"),
        must_visit_ids=(),
        interest_tags=(),
        confirmed_reservation_ids=(),
        rest_intervals=(),
        nodes=sample.nodes,
        legs=sample.legs,
        order=("SYN-A", "SYN-D"),
    )
    report("示例 2 预约未确认：时间轴可行但未来硬约束不通过（手算预期 13:48 结束）", calculate(reserved))

    # ---- 示例 3：剩余模式仅返程、已付超预算（T0 手算 HC-4）----
    remaining = CalcRequest(
        request_id="DEMO-REMAINING",
        mode=MODE_REMAINING,
        date="2026-10-24",
        origin_id="SYN-O0",
        depart_sod=0,
        deadline_sod=64800,
        budget_cents=10000,  # 100.00 元
        candidate_ids=("SYN-A", "SYN-B", "SYN-C", "SYN-D", "SYN-E"),
        must_visit_ids=("SYN-C",),
        interest_tags=(),
        confirmed_reservation_ids=(),
        rest_intervals=(),
        nodes=sample.nodes,
        legs=sample.legs,
        order=(),
        execution=ExecutionSnapshot(
            current_sod=57600,  # 16:00
            current_location_id="SYN-E",
            visits=(
                VisitRecord("SYN-C", result="completed"),
                VisitRecord("SYN-D", result="completed"),
                VisitRecord("SYN-E", result="completed"),
            ),
            payments=(
                Payment("SYN-C", Money.known(4500)),
                Payment("SYN-E", Money.known(5000)),
                Payment("SYN-D", Money.known(2500)),
            ),
            history_deviations=(
                HistoryDeviation(kind="overspend", detail="原 100 元条件下已超支 20 元", amount_cents=2000),
            ),
        ),
    )
    report("示例 3 剩余模式仅返程：已付 120 元对 100 元预算（手算预期 16:33 返回、超 20 元）", calculate(remaining))

    # ---- 示例 4：仍在游览的当前活动（P09）----
    in_progress = CalcRequest(
        request_id="DEMO-CURRENT-ACTIVITY",
        mode=MODE_REMAINING,
        date="2026-10-24",
        origin_id="SYN-O0",
        depart_sod=0,
        deadline_sod=64800,
        budget_cents=5000,
        candidate_ids=("SYN-A",),
        must_visit_ids=("SYN-A",),
        interest_tags=(),
        confirmed_reservation_ids=(),
        rest_intervals=(),
        nodes=sample.nodes,
        legs=sample.legs,
        order=(),
        execution=ExecutionSnapshot(
            current_sod=41400,  # 11:30
            current_location_id="SYN-A",
            visits=(VisitRecord("SYN-A", arrive_sod=39600, visit_start_sod=39600),),
            current_activity=CurrentActivity("SYN-A", 39600, 46800),  # 11:00 开始，预计 13:00 离开
        ),
    )
    report("示例 4 仍在游览：预计离开只作预测，时间线从预计离开续算（手算预期 13:16 返回）", calculate(in_progress))

    # ---- 示例 5：不可行方案的违反信息（供日后评价不可行 GA 个体）----
    infeasible = CalcRequest(
        request_id="DEMO-INFEASIBLE",
        mode=MODE_INITIAL,
        date="2026-10-24",
        origin_id="SYN-O0",
        depart_sod=35100,
        deadline_sod=54000,  # 15:00，故意早于实际结束时刻
        budget_cents=8000,  # 80.00 元，故意低于门票合计
        candidate_ids=("SYN-A", "SYN-C", "SYN-E"),
        must_visit_ids=("SYN-A",),  # 必去不在顺序中
        interest_tags=(),
        confirmed_reservation_ids=(),
        rest_intervals=(),
        nodes=sample.nodes,
        legs=sample.legs,
        order=("SYN-C", "SYN-E"),
    )
    result = calculate(infeasible)
    report("示例 5 不可行方案：同时超时限、必去遗漏、超预算（手算预期 16:28 结束、超 5280 秒、超 1500 分）", result)
    print(f"违反项数 hard_violation_count = {result.hard_violation_count}")
    print(f"时间超限秒 deadline_overrun_seconds = {result.deadline_overrun_seconds}")
    print(f"预算超限分 budget_overrun_cents = {result.budget_overrun_cents}")
    print()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
