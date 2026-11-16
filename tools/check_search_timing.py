"""本机时间测量：为墙钟安全上限提供取值依据。

用默认参数（P06 工程起点）在开发案例上重复测量，记录实测耗时分布。
耗时只用于安全上限，不作为性能承诺。

用法：
    .venv\\Scripts\\python.exe tools\\check_search_timing.py
"""

from __future__ import annotations

import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tripcalc import load_sample  # noqa: E402

from routesearch import (  # noqa: E402
    DEFAULT_PARAMS,
    MODE_INITIAL,
    MODE_REMAINING,
    SearchInput,
    run_measured_search,
)
from tripcalc import CurrentActivity, ExecutionSnapshot, Money, Payment, VisitRecord  # noqa: E402

SAMPLE = ROOT / "data" / "synthetic" / "SYN-DS-T0-v1.json"
SEEDS = (1, 2, 3, 17, 20261025)


def build(*, mode, searchable, must_visit, execution=None, deadline=64800, budget=8000, tags=("历史", "自然")):
    dataset = load_sample(SAMPLE)
    return SearchInput(
        mode=mode,
        date="2026-10-24",
        origin_id="SYN-O0",
        depart_sod=35100,
        deadline_sod=deadline,
        budget_cents=budget,
        interest_tags=tags,
        reservation_ids=(),
        rest_intervals=(),
        nodes=dataset.nodes,
        legs=dataset.legs,
        searchable_ids=tuple(searchable),
        must_visit_ids=tuple(must_visit),
        execution=execution,
        dataset_note="SYN-DS-T0/1.0.0",
        request_id="timing",
    )


def measure(label: str, search_input) -> dict:
    durations = []
    submissions = []
    for seed in SEEDS:
        result = run_measured_search(search_input, DEFAULT_PARAMS, seed=seed)
        durations.append(result.measurements["duration_ms"])
        submissions.append(result.outcome.counts["submissions"])
    summary = {
        "label": label,
        "runs": len(durations),
        "min_ms": min(durations),
        "median_ms": int(statistics.median(durations)),
        "max_ms": max(durations),
        "mean_ms": int(statistics.fmean(durations)),
        "submissions": submissions,
    }
    print(
        "%-22s 运行 %d 次：min=%d ms 中位=%d ms 均值=%d ms max=%d ms；提交=%s"
        % (
            label,
            summary["runs"],
            summary["min_ms"],
            summary["median_ms"],
            summary["mean_ms"],
            summary["max_ms"],
            submissions,
        )
    )
    return summary


def main() -> int:
    attractions = ("SYN-A", "SYN-B", "SYN-C", "SYN-D", "SYN-E")
    results = []
    results.append(measure("初始·5 景点·全候选", build(mode=MODE_INITIAL, searchable=attractions, must_visit=("SYN-A",))))

    execution = ExecutionSnapshot(
        current_sod=46800,
        current_location_id="SYN-A",
        visits=(
            VisitRecord(node_id="SYN-B", arrive_sod=36300, visit_start_sod=36300, leave_sod=41700, result="completed"),
            VisitRecord(node_id="SYN-A", arrive_sod=43200, visit_start_sod=43200),
        ),
        payments=(Payment("SYN-B", Money.known(0)),),
        current_activity=CurrentActivity(node_id="SYN-A", visit_start_sod=43200, estimated_leave_sod=50400),
    )
    results.append(
        measure(
            "剩余·3 候选·含当前活动",
            build(
                mode=MODE_REMAINING,
                searchable=("SYN-C", "SYN-D", "SYN-E"),
                must_visit=(),
                execution=execution,
                deadline=68400,
            ),
        )
    )
    results.append(
        measure("初始·2 景点·预算用尽", build(mode=MODE_INITIAL, searchable=("SYN-A", "SYN-B"), must_visit=()))
    )

    worst = max(item["max_ms"] for item in results)
    cap_ms = DEFAULT_PARAMS.wall_clock_limit_seconds * 1000
    print()
    print(
        "最坏实测：%d ms；默认墙钟上限：%.1f 秒（约为实测最坏的 %.0f 倍）"
        % (worst, DEFAULT_PARAMS.wall_clock_limit_seconds, cap_ms / max(worst, 1))
    )
    print("说明：上限用于保护交互请求不被卡住，不作为性能承诺；触发时保留已得结果并标记停止原因。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
