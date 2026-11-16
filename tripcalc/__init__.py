"""统一核算模块的公开入口。

用法（最小示例）：

    from tripcalc import CalcRequest, Interval, Money, Duration, ValueStatus, calculate

    result = calculate(request)
    print(result.formally_passed, result.conflicts)

本包只使用标准库，不依赖 Django、数据库或网络。
"""

from __future__ import annotations

from .calculator import calculate
from .model import (
    KIND_ATTRACTION,
    KIND_ORIGIN,
    MODE_INITIAL,
    MODE_REMAINING,
    RESULT_COMPLETED,
    RESULT_LEFT_EARLY,
    SEG_DRIVE,
    SEG_FIXED_ACTIVITY,
    SEG_REST,
    SEG_VISIT,
    SEG_WAIT,
    CalcRequest,
    CalcResult,
    Conflict,
    CurrentActivity,
    Deviation,
    Duration,
    ExecutionSnapshot,
    HistoryDeviation,
    InterestLine,
    Interval,
    LegSnapshot,
    Money,
    NodeSnapshot,
    Payment,
    Segment,
    TicketLine,
    ValueStatus,
    VisitRecord,
)
from .sample import (
    SampleDataset,
    apply_fixture,
    leg_seconds,
    list_fixtures,
    load_sample,
    node_by_id,
)

__all__ = [
    "calculate",
    "CalcRequest",
    "CalcResult",
    "Conflict",
    "CurrentActivity",
    "Deviation",
    "Duration",
    "ExecutionSnapshot",
    "HistoryDeviation",
    "InterestLine",
    "Interval",
    "LegSnapshot",
    "Money",
    "NodeSnapshot",
    "Payment",
    "SampleDataset",
    "Segment",
    "TicketLine",
    "ValueStatus",
    "VisitRecord",
    "apply_fixture",
    "leg_seconds",
    "list_fixtures",
    "load_sample",
    "node_by_id",
    "KIND_ATTRACTION",
    "KIND_ORIGIN",
    "MODE_INITIAL",
    "MODE_REMAINING",
    "RESULT_COMPLETED",
    "RESULT_LEFT_EARLY",
    "SEG_DRIVE",
    "SEG_FIXED_ACTIVITY",
    "SEG_REST",
    "SEG_VISIT",
    "SEG_WAIT",
]
