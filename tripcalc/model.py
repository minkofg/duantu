"""统一核算的公开数据模型。

纯标准库实现：不导入 Django、不访问数据库、不发起网络请求。
所有输入对象都是不可变（frozen）数据类且只使用不可变字段，核算过程不会修改调用方对象。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

# 当日时刻的取值范围：整数秒，[0, 86400)
SOD_MIN = 0
SOD_MAX = 86400

MODE_INITIAL = "initial"
MODE_REMAINING = "remaining"

KIND_ORIGIN = "origin"
KIND_ATTRACTION = "attraction"

RESULT_COMPLETED = "completed"
RESULT_LEFT_EARLY = "left_early"

SEG_DRIVE = "drive"
SEG_WAIT = "wait"
SEG_VISIT = "visit"
SEG_REST = "rest"
SEG_FIXED_ACTIVITY = "fixed_activity"

DEVIATION_KIND_LATE = "late_arrival"
DEVIATION_KIND_OVERSPEND = "overspend"
DEVIATION_KIND_MISSED_REST = "missed_rest"
DEVIATION_KIND_OTHER = "other"


class ValueStatus(str, Enum):
    """三态取值状态。unknown 与 known 的 0 是不同事实。"""

    KNOWN = "known"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"


@dataclass(frozen=True)
class Money:
    """金额：整数分。status 为 known 时 cents 必为 >= 0 的整数。"""

    status: ValueStatus
    cents: int | None = None

    @staticmethod
    def known(cents: int) -> "Money":
        return Money(ValueStatus.KNOWN, cents)

    @staticmethod
    def free() -> "Money":
        """确认免费：known + 0 分，与 unknown 不同。"""

        return Money(ValueStatus.KNOWN, 0)

    @staticmethod
    def unknown() -> "Money":
        return Money(ValueStatus.UNKNOWN, None)

    @staticmethod
    def not_applicable() -> "Money":
        return Money(ValueStatus.NOT_APPLICABLE, None)


@dataclass(frozen=True)
class Duration:
    """时长：整数秒。status 为 known 时 seconds 必为 > 0 的整数。"""

    status: ValueStatus
    seconds: int | None = None

    @staticmethod
    def known(seconds: int) -> "Duration":
        return Duration(ValueStatus.KNOWN, seconds)

    @staticmethod
    def unknown() -> "Duration":
        return Duration(ValueStatus.UNKNOWN, None)

    @staticmethod
    def not_applicable() -> "Duration":
        return Duration(ValueStatus.NOT_APPLICABLE, None)


@dataclass(frozen=True)
class Interval:
    """半开区间 [start_sod, end_sod)，单位为当日整数秒。"""

    start_sod: int
    end_sod: int
    label: str = ""


@dataclass(frozen=True)
class NodeSnapshot:
    node_id: str
    name: str
    kind: str
    enabled: bool
    tags: tuple[str, ...]
    ticket: Money
    visit_duration: Duration
    open_windows: tuple[Interval, ...]
    open_windows_status: ValueStatus
    requires_reservation: bool
    rest_allowed: bool
    last_entry_sod: int | None = None
    entry_window: Interval | None = None


@dataclass(frozen=True)
class LegSnapshot:
    """有向路段。正反两个方向必须分别提供。"""

    from_node_id: str
    to_node_id: str
    seconds: int


@dataclass(frozen=True)
class Payment:
    """已确认实际支付的门票金额（单次入园）。"""

    node_id: str
    amount: Money


@dataclass(frozen=True)
class VisitRecord:
    """某景点的实际执行记录。result 为 completed / left_early / None。"""

    node_id: str
    arrive_sod: int | None = None
    visit_start_sod: int | None = None
    leave_sod: int | None = None
    result: str | None = None


@dataclass(frozen=True)
class CurrentActivity:
    """仍在游览的当前活动（P09）。预计离开是预测，不是实际记录。"""

    node_id: str
    visit_start_sod: int
    estimated_leave_sod: int


@dataclass(frozen=True)
class HistoryDeviation:
    """已发生的历史偏差。核算原样保留，不因新条件通过而抹掉。"""

    kind: str
    detail: str
    node_id: str | None = None
    amount_cents: int | None = None
    seconds: int | None = None


@dataclass(frozen=True)
class ExecutionSnapshot:
    current_sod: int
    current_location_id: str
    visits: tuple[VisitRecord, ...] = ()
    payments: tuple[Payment, ...] = ()
    current_activity: CurrentActivity | None = None
    rests_done: tuple[Interval, ...] = ()
    rests_missed: tuple[Interval, ...] = ()
    history_deviations: tuple[HistoryDeviation, ...] = ()


@dataclass(frozen=True)
class CalcRequest:
    """统一核算的完整显式输入。order 在 remaining 模式下表示待执行景点顺序。"""

    request_id: str
    mode: str
    date: str
    origin_id: str
    depart_sod: int
    deadline_sod: int
    budget_cents: int
    candidate_ids: tuple[str, ...]
    must_visit_ids: tuple[str, ...]
    interest_tags: tuple[str, ...]
    confirmed_reservation_ids: tuple[str, ...]
    rest_intervals: tuple[Interval, ...]
    nodes: tuple[NodeSnapshot, ...]
    legs: tuple[LegSnapshot, ...]
    order: tuple[str, ...]
    execution: ExecutionSnapshot | None = None
    destination_id: str | None = None
    allow_empty_day: bool = False


@dataclass(frozen=True)
class Segment:
    kind: str
    start_sod: int
    end_sod: int
    node_id: str | None = None
    from_node_id: str | None = None
    to_node_id: str | None = None
    label: str = ""
    is_prediction: bool = False

    @property
    def seconds(self) -> int:
        return self.end_sod - self.start_sod


@dataclass(frozen=True)
class Conflict:
    """结构化冲突或输入错误。expected/actual/detail 用于说明偏差，无法确定时为 None。"""

    code: str
    message: str
    node_id: str | None = None
    from_node_id: str | None = None
    to_node_id: str | None = None
    expected: object = None
    actual: object = None
    detail: object = None


@dataclass(frozen=True)
class Deviation:
    code: str
    message: str
    node_id: str | None = None
    amount_cents: int | None = None
    seconds: int | None = None
    detail: object = None


@dataclass(frozen=True)
class TicketLine:
    node_id: str
    source: str
    cents: int


@dataclass(frozen=True)
class InterestLine:
    node_id: str
    matched_tags: tuple[str, ...]
    score: int


@dataclass(frozen=True)
class CalcResult:
    request_id: str
    mode: str
    dataset_note: str
    fully_calculable: bool
    timeline_feasible: bool
    future_hard_constraints_passed: bool
    budget_passed: bool
    formally_passed: bool
    return_only: bool
    return_only_eligible: bool
    segments: tuple[Segment, ...] = ()
    timeline_start_sod: int | None = None
    return_sod: int | None = None
    finish_sod: int | None = None
    total_drive_seconds: int | None = None
    total_wait_seconds: int | None = None
    total_visit_seconds: int | None = None
    total_rest_seconds: int | None = None
    planned_node_ids: tuple[str, ...] = ()
    must_visit_satisfied_ids: tuple[str, ...] = ()
    must_visit_unmet_ids: tuple[str, ...] = ()
    interest_score: int | None = None
    interest_lines: tuple[InterestLine, ...] = ()
    ticket_lines: tuple[TicketLine, ...] = ()
    paid_total_cents: int | None = None
    future_due_total_cents: int | None = None
    cumulative_ticket_cents: int | None = None
    budget_cents: int = 0
    budget_overrun_cents: int | None = None
    deadline_sod: int = 0
    deadline_overrun_seconds: int | None = None
    hard_violation_count: int = 0
    conflicts: tuple[Conflict, ...] = ()
    deviations: tuple[Deviation, ...] = ()
    errors: tuple[Conflict, ...] = ()
