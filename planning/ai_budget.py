"""系统预算账本：付费前预留、有合法用量再结算。

规则（派发单 §3）：
- 内部用**微元**记账（1 分 = 10 000 微元），汇总后才换分显示，微额不按每次整分取整；
- 所有调用走**同一个 SQLite 原子额度入口**，并发不能超额；
- 每次预留/结算绑定**唯一调用 ID**，结算用原子 CAS，同 ID 重复结算不重扣、不重复释放；
- 价格快照绑定该次调用，结算时不重读可变价表；
- 预留失败不得结算或释放未成功占用的额度；
- 未知 usage / 网络失败保持**未知费用 + 保守占用**，不记实际 0、也不记成实际预留额；
- 区分三种口径：保守占用（reserved）、usage 价格估算（estimate）、账户实扣（未知）。

SQLite 没有行锁，这里用带条件的 UPDATE（`UPDATE ... WHERE 剩余额度足够`）实现原子占用：
`updated == 1` 才算占用成功，并发下只有一个请求能拿到额度。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field

from django.db import OperationalError, connections, router, transaction
from django.db.models import F
from django.utils import timezone

from aiadapter import PriceTable

from .errors import InvalidInput, StorageBusy
from .models import AiBudget, AiLedger, AiLedgerStatus, MICROS_PER_CENT

#: 额度入口遇到 SQLite 写锁时的等待与本地重试（不涉及任何外部调用）
BUSY_TIMEOUT_MS = 20_000
BUSY_RETRY_ATTEMPTS = 6
BUSY_RETRY_SLEEP = 0.05

COST_RESERVED = "reserved"
COST_ESTIMATE = "estimate"
COST_UNKNOWN = "unknown"


@dataclass
class Reservation:
    """一次调用的额度占用；`reserve()` 成功后带上唯一 `call_uid`。"""

    micros: int
    input_tokens: int
    output_tokens: int
    price_version: str = ""
    call_uid: str = ""
    reserved: bool = False
    stage: str = ""
    price: dict = field(default_factory=dict)

    @property
    def cents(self) -> int:
        """展示用：由微元汇总后换算（向上取整只用于显示，不用于记账）。"""

        return -(-int(self.micros) // MICROS_PER_CENT)

    def as_dict(self) -> dict:
        return {
            "call_uid": self.call_uid,
            "micros": self.micros,
            "cents": self.cents,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "price_version": self.price_version,
            "reserved": self.reserved,
        }


def _prepare_budget_write() -> str:
    """显式设置本连接的 SQLite 写锁等待时间。

    测试与部署环境的 OPTIONS 可能不带 timeout；额度入口不依赖外部配置，
    自己保证「等锁而不是立刻报错」。
    """

    database = router.db_for_write(AiBudget)
    with connections[database].cursor() as cursor:
        cursor.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return database


def _atomic_with_busy_retry(fn):
    """额度入口的本地重试：SQLite 写锁冲突时短暂等待再试。

    这是**本地数据库锁**重试，不涉及外部调用、不产生费用，条件更新只在余额足够时生效，
    因此不会覆盖别处已经写入的事实；与「不给模型调用做隐式重试」是两件事。
    重试用尽后按项目既有约定返回**结构化忙碌**，不做无限重试，也不静默丢额度。
    """

    last: Exception | None = None
    for attempt in range(BUSY_RETRY_ATTEMPTS):
        try:
            return fn()
        except OperationalError as exc:
            text = str(exc).lower()
            if "locked" not in text and "busy" not in text:
                raise
            last = exc
            time.sleep(BUSY_RETRY_SLEEP * (attempt + 1))
    raise StorageBusy("额度入口暂时被其他写入占用，本次未占用额度，请稍后重试。") from last


def price_table_from_budget(budget: AiBudget) -> PriceTable:
    return PriceTable(
        version=budget.price_version,
        source_date=budget.price_source_date,
        input_micros_per_million=budget.input_micros_per_million,
        cached_input_micros_per_million=budget.cached_input_micros_per_million,
        output_micros_per_million=budget.output_micros_per_million,
        source_note=budget.price_source_note,
    )


def estimate_reservation(
    *,
    budget: AiBudget,
    input_token_upper_bound: int,
    max_output_tokens: int,
    stage: str = "",
    price: PriceTable | None = None,
) -> Reservation:
    """按**高峰 + 全部输入未命中 + 最大输出**的保守上界估算预留（微元）。

    `price` 优先：服务端配置里已核实的价格表生效时，不要求用户再去数据库另填一份。
    """

    table = price if (price is not None and price.configured) else price_table_from_budget(budget)
    if not table.configured:
        raise InvalidInput("价格表未配置，无法预留额度；实时调用按规则禁用。")
    micros = table.estimate_micros(
        prompt_tokens=int(input_token_upper_bound),
        cached_tokens=0,
        completion_tokens=int(max_output_tokens),
    )
    return Reservation(
        micros=int(micros),
        input_tokens=int(input_token_upper_bound),
        output_tokens=int(max_output_tokens),
        price_version=table.version,
        stage=stage,
        price=table.as_dict(),
    )


def reservation_price_table(reservation: Reservation) -> PriceTable:
    """本次调用**实际生效**的价格表（来自 Reservation 捕获的快照）。

    文件/环境价表已配置而数据库价表为空是正常支持路径；
    已有有效 Reservation 一律以它为准，不在 reserve/settle 阶段改读当前全局价表。
    """

    price = reservation.price or {}
    return PriceTable(
        version=str(price.get("version") or reservation.price_version),
        source_date=str(price.get("source_date", "")),
        input_micros_per_million=int(price.get("input_micros_per_million", 0) or 0),
        cached_input_micros_per_million=int(price.get("cached_input_micros_per_million", 0) or 0),
        output_micros_per_million=int(price.get("output_micros_per_million", 0) or 0),
        source_note=str(price.get("source_note", "")),
    )


def reserve(reservation: Reservation) -> bool:
    """原子占用额度并登记账项；额度不足返回 False，写锁冲突抛结构化忙碌。"""

    if reservation.reserved:
        return True
    if reservation.micros <= 0:
        reservation.call_uid = reservation.call_uid or uuid.uuid4().hex
        reservation.reserved = True
        return True

    # 先在事务外确保账本行存在：SQLite 下「先读后写」会在并发时直接拿到 SQLITE_BUSY
    budget_database = _prepare_budget_write()
    budget = AiBudget.current()
    # 账项价格快照绑定**本次 Reservation 捕获的实际生效价表**；
    # 数据库价表为空但文件/环境价表已配置时，这里必须写文件价表，否则结算会退化成未知。
    snapshot = reservation_price_table(reservation)
    if not snapshot.configured:
        snapshot = price_table_from_budget(budget)

    def _claim() -> bool:
        with transaction.atomic(using=budget_database):
            updated = AiBudget.objects.filter(
                pk=1,
                budget_micros__gte=F("reserved_micros") + F("spent_micros") + reservation.micros,
            ).update(reserved_micros=F("reserved_micros") + reservation.micros)
            if not updated:
                return False
            reservation.call_uid = reservation.call_uid or uuid.uuid4().hex
            reservation.reserved = True
            AiLedger.objects.create(
                call_uid=reservation.call_uid,
                stage=reservation.stage,
                status=AiLedgerStatus.RESERVED,
                reserved_micros=reservation.micros,
                price_version=snapshot.version,
                price_source_date=snapshot.source_date,
                input_micros_per_million=snapshot.input_micros_per_million,
                cached_input_micros_per_million=snapshot.cached_input_micros_per_million,
                output_micros_per_million=snapshot.output_micros_per_million,
                cost_basis=COST_RESERVED,
                note="按高峰 + 全部输入未命中 + 最大输出的保守上界预留",
            )
        return True

    return _atomic_with_busy_retry(_claim)


def micros_from_usage(*, reservation: Reservation, usage) -> int | None:
    """用**账项里的价格快照**按 usage 估算微元；usage 未知返回 None。

    账项快照缺失（例如历史记录或早期版本写入）时回退到 Reservation 捕获的价表，
    仍然**不**改读当前全局价表。
    """

    if usage is None or not getattr(usage, "known", False):
        return None
    ledger = AiLedger.objects.filter(call_uid=reservation.call_uid).first()
    table = PriceTable()
    if ledger is not None:
        table = PriceTable(
            version=ledger.price_version,
            source_date=ledger.price_source_date,
            input_micros_per_million=ledger.input_micros_per_million,
            cached_input_micros_per_million=ledger.cached_input_micros_per_million,
            output_micros_per_million=ledger.output_micros_per_million,
        )
    if not table.configured:
        table = reservation_price_table(reservation)
    if not table.configured:
        return None
    return table.estimate_micros(
        prompt_tokens=usage.prompt_tokens or 0,
        cached_tokens=usage.cached_tokens or 0,
        completion_tokens=usage.completion_tokens or 0,
    )


def settle(*, reservation: Reservation, actual_micros: int | None, usage=None, note: str = "") -> dict:
    """结算一次调用（幂等）。

    - `reservation` 未成功占用 → 不做任何状态变更；
    - 同一 `call_uid` 重复结算 → 原子 CAS 失败，**状态不变**；
    - `actual_micros` 为 None（usage/价格未知）→ 保留保守占用，不记实际 0。
    """

    if not reservation.reserved:
        return {"settled": False, "charged_micros": None, "charged_cents": None,
                "cost_basis": COST_UNKNOWN, "note": "预留未成功，不结算"}

    if actual_micros is None:
        charged_micros = reservation.micros
        cost_basis = COST_RESERVED
        basis_note = note or "用量未知，保留保守占用（不记为实际 0）"
    else:
        charged_micros = max(0, int(actual_micros))
        cost_basis = COST_ESTIMATE
        basis_note = note or "按 usage 与账项价格快照的保守估算（不是账户实扣）"

    budget_database = _prepare_budget_write()
    AiBudget.current()

    def _settle_once() -> dict:
        with transaction.atomic(using=budget_database):
            claimed = AiLedger.objects.filter(
                call_uid=reservation.call_uid, status=AiLedgerStatus.RESERVED
            ).update(
                status=AiLedgerStatus.SETTLED,
                settled_micros=charged_micros,
                cost_basis=cost_basis,
                note=basis_note[:200],
                settled_at=timezone.now(),
                usage=usage.as_dict() if usage is not None else {},
            )
            if not claimed:
                return {"settled": False, "charged_micros": None, "charged_cents": None,
                        "cost_basis": COST_UNKNOWN, "note": "该调用已结算，未重复扣费"}
            AiBudget.objects.filter(pk=1).update(
                reserved_micros=F("reserved_micros") - reservation.micros,
                spent_micros=F("spent_micros") + charged_micros,
            )
        return {
            "settled": True,
            "charged_micros": charged_micros,
            "charged_cents": -(-charged_micros // MICROS_PER_CENT),
            "cost_basis": cost_basis,
            "note": basis_note,
        }

    return _atomic_with_busy_retry(_settle_once)


def release(*, reservation: Reservation, note: str = "") -> bool:
    """未发生调用时释放预留（例如预留后立刻失败）；已结算或未占用则不动。"""

    if not reservation.reserved:
        return False
    budget_database = _prepare_budget_write()
    AiBudget.current()

    def _release_once() -> bool:
        with transaction.atomic(using=budget_database):
            claimed = AiLedger.objects.filter(
                call_uid=reservation.call_uid, status=AiLedgerStatus.RESERVED
            ).update(
                status=AiLedgerStatus.VOID,
                settled_micros=0,
                cost_basis=COST_RESERVED,
                note=(note or "调用未发生，释放预留")[:200],
                settled_at=timezone.now(),
            )
            if not claimed:
                return False
            AiBudget.objects.filter(pk=1).update(reserved_micros=F("reserved_micros") - reservation.micros)
        return True

    return _atomic_with_busy_retry(_release_once)


def budget_status() -> dict:
    budget = AiBudget.current()
    return {
        "budget_cents": budget.budget_cents,
        "reserved_cents": budget.reserved_cents,
        "spent_cents": budget.spent_cents,
        "remaining_cents": budget.remaining_cents,
        "budget_micros": budget.budget_micros,
        "reserved_micros": budget.reserved_micros,
        "spent_micros": budget.spent_micros,
        "remaining_micros": budget.remaining_micros,
        "price_configured": budget.price_configured,
        "price_version": budget.price_version,
        "price_source_date": budget.price_source_date,
        "model_id": budget.model_id,
    }


__all__ = [
    "COST_ESTIMATE",
    "COST_RESERVED",
    "COST_UNKNOWN",
    "MICROS_PER_CENT",
    "Reservation",
    "budget_status",
    "estimate_reservation",
    "micros_from_usage",
    "price_table_from_budget",
    "release",
    "reservation_price_table",
    "reserve",
    "settle",
]
