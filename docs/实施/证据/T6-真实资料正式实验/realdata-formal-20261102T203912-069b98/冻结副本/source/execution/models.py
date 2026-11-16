"""执行事实：实际游览记录、已付门票、休息完成/错过、历史偏差与纠错。

不变量：
- 实际记录只能指向景点；起点不能冒充已完成景点。
- 实际到达/开始/离开不得晚于用户报告的当前时刻；缺省字段保持缺省，不凭空补齐。
- 纠错保留前后值，不直接覆写历史。
"""

from __future__ import annotations

from django.db import models

from catalog.models import Place
from planning.models import Trip


class VisitResult(models.TextChoices):
    COMPLETED = "completed", "已完成游览"
    LEFT_EARLY = "left_early", "中途离开"


class RestFactKind(models.TextChoices):
    DONE = "done", "已完成休息"
    MISSED = "missed", "已错过休息"


class TripVisit(models.Model):
    """每个景点最多一条实际记录。"""

    trip = models.ForeignKey(Trip, on_delete=models.CASCADE, related_name="visits")
    place = models.ForeignKey(Place, on_delete=models.PROTECT, related_name="+")
    arrive_sod = models.IntegerField(null=True, blank=True, verbose_name="实际到达")
    visit_start_sod = models.IntegerField(null=True, blank=True, verbose_name="实际游览开始")
    leave_sod = models.IntegerField(null=True, blank=True, verbose_name="实际离开")
    result = models.CharField(max_length=16, choices=VisitResult.choices, null=True, blank=True, verbose_name="游览结果")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("trip", "place")]
        ordering = ["place__code"]
        verbose_name = "实际游览记录"

    def __str__(self) -> str:
        return f"{self.trip_id}:{self.place.code}"

    @property
    def is_in_progress(self) -> bool:
        """仍在游览：有开始、没有离开、没有结果。"""

        return (
            self.visit_start_sod is not None and self.leave_sod is None and self.result is None
        )


class TripPayment(models.Model):
    """已确认实际支付的门票金额；`amount_known=False` 表示未知，与 0 元区分。"""

    trip = models.ForeignKey(Trip, on_delete=models.CASCADE, related_name="payments")
    place = models.ForeignKey(Place, on_delete=models.PROTECT, related_name="+")
    amount_cents = models.IntegerField(null=True, blank=True)
    amount_known = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [("trip", "place")]
        ordering = ["place__code"]
        verbose_name = "已付门票"

    def __str__(self) -> str:
        return f"{self.trip_id}:{self.place.code}"


class TripRestFact(models.Model):
    trip = models.ForeignKey(Trip, on_delete=models.CASCADE, related_name="rest_facts")
    start_sod = models.IntegerField()
    end_sod = models.IntegerField()
    kind = models.CharField(max_length=16, choices=RestFactKind.choices)
    note = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["start_sod"]
        verbose_name = "休息事实"

    def __str__(self) -> str:
        return f"[{self.start_sod},{self.end_sod}) {self.kind}"


class TripDeviation(models.Model):
    """历史偏差：原样保留，不因新条件通过而抹掉。"""

    trip = models.ForeignKey(Trip, on_delete=models.CASCADE, related_name="deviations")
    kind = models.CharField(max_length=40)
    detail = models.CharField(max_length=200)
    amount_cents = models.IntegerField(null=True, blank=True)
    seconds = models.IntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        verbose_name = "历史偏差"

    def __str__(self) -> str:
        return f"{self.kind}: {self.detail}"


class Correction(models.Model):
    """纠错记录：保留前后值与修订号，不丢原事实。"""

    trip = models.ForeignKey(Trip, on_delete=models.CASCADE, related_name="corrections")
    target = models.CharField(max_length=20, verbose_name="目标类型")
    target_id = models.IntegerField(null=True, blank=True)
    field = models.CharField(max_length=40, verbose_name="字段")
    old_value = models.CharField(max_length=200, blank=True)
    new_value = models.CharField(max_length=200, blank=True)
    reason = models.CharField(max_length=200, verbose_name="纠错说明")
    revision = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "纠错记录"

    def __str__(self) -> str:
        return f"{self.target}.{self.field}: {self.old_value} -> {self.new_value}"
