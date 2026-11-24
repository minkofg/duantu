"""行程、条件版本、计划版本、预览与幂等记录。

不变量：
- `ConditionVersion` 确认后不可变；预约陈述绑定 `Trip.trip_date`。
- 采用只写 `PlanVersion(kind=adopted)`；预览不覆盖当前采用计划。
- 任何行程相关写入先以「带预期 revision 的条件更新」取得写入资格。
"""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.urls import reverse

from catalog.models import CatalogState, Place

from .errors import StaleRevision


class TripStatus(models.TextChoices):
    NOT_STARTED = "not_started", "未开始"
    IN_PROGRESS = "in_progress", "执行中"
    FINISHED = "finished", "已结束"


class PlanMode(models.TextChoices):
    INITIAL = "initial", "初始"
    REMAINING = "remaining", "剩余"


class PlanKind(models.TextChoices):
    DRAFT = "draft", "草稿"
    ADOPTED = "adopted", "已采用"


class CandidateEntry(models.Model):
    """本人的长期收藏。is_must_visit保留给旧接口；新助手导入不读取全局必去。"""

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="candidates")
    place = models.ForeignKey(Place, on_delete=models.CASCADE, related_name="candidate_entries")
    is_must_visit = models.BooleanField(default=False, verbose_name="必去")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("owner", "place")]
        ordering = ["place__code"]
        verbose_name = "候选景点"

    def __str__(self) -> str:
        return f"{self.owner} - {self.place.code}"


class MultiDayPlan(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="multiday_plans")
    name = models.CharField(max_length=80)
    start_date = models.DateField()
    end_date = models.DateField()
    origin = models.ForeignKey(Place, on_delete=models.PROTECT, related_name="+")
    lodging = models.ForeignKey(Place, on_delete=models.PROTECT, related_name="+")
    budget_cents = models.PositiveIntegerField()
    conditions = models.JSONField()
    days = models.JSONField()
    catalog_revision = models.PositiveIntegerField()
    adopted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class Trip(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="trips")
    name = models.CharField(max_length=80)
    trip_date = models.DateField()
    multiday = models.ForeignKey(MultiDayPlan, null=True, blank=True, on_delete=models.CASCADE, related_name="daily_trips")
    day_destination = models.ForeignKey(Place, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    status = models.CharField(max_length=16, choices=TripStatus.choices, default=TripStatus.NOT_STARTED)
    # Legacy column retained for databases and fixtures created before archive was removed.
    is_archived = models.BooleanField(default=False, verbose_name="已归档")
    revision = models.PositiveIntegerField(default=0, verbose_name="行程修订号")
    #: T5：从公开路线复制来的**参考顺序**（不是已确认计划，需本人确认条件后再核算）
    reference_order = models.JSONField(default=list, blank=True, verbose_name="参考顺序")

    current_condition = models.ForeignKey(
        "ConditionVersion", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    adopted_plan = models.ForeignKey(
        "PlanVersion", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    # 执行开始后冻结的引用资料（{code: version_id} / {"from->to": leg_id} / {code: [tag,...]}）
    frozen_versions = models.JSONField(default=dict, blank=True)
    frozen_legs = models.JSONField(default=dict, blank=True)
    frozen_tags = models.JSONField(default=dict, blank=True)

    # 用户手报的当前状态
    reported_current_sod = models.IntegerField(null=True, blank=True)
    reported_location = models.ForeignKey(
        Place, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    current_activity_place = models.ForeignKey(
        Place, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    estimated_leave_sod = models.IntegerField(null=True, blank=True)

    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "行程"

    def __str__(self) -> str:
        return f"{self.name}（{self.get_status_display()}）"

    def get_absolute_url(self) -> str:
        return reverse("planning:trip_detail", args=[self.pk])

    def claim_write(self, expected_revision: int) -> None:
        """带预期 revision 的条件更新：取得写入资格，否则拒绝。

        SQLite 没有行锁，这里用单条 UPDATE 的原子性代替 `select_for_update`。
        """

        updated = (
            Trip.objects.filter(pk=self.pk, owner_id=self.owner_id, revision=expected_revision)
            .update(revision=models.F("revision") + 1)
        )
        if not updated:
            raise StaleRevision(
                "页面上的行程修订号已落后，写入被拒绝，请刷新后重试。",
                expected=expected_revision,
                actual=Trip.objects.filter(pk=self.pk).values_list("revision", flat=True).first(),
            )
        self.refresh_from_db(fields=["revision"])

    def next_condition_version_no(self) -> int:
        latest = self.conditions.order_by("-version_no").values_list("version_no", flat=True).first()
        return (latest or 0) + 1

    def next_plan_version_no(self) -> int:
        latest = self.plans.order_by("-version_no").values_list("version_no", flat=True).first()
        return (latest or 0) + 1

    def invalidate_previews(self, reason: str) -> int:
        return self.previews.filter(is_valid=True).update(is_valid=False, invalid_reason=reason)

    def plan_status(self) -> dict:
        """当前采用计划是否仍是“当前有效”的分项口径，用于界面区分而不是一个含糊的绿色状态。"""

        plan = self.adopted_plan
        condition = self.current_condition
        if plan is None:
            return {
                "has_plan": False,
                "condition_stale": False,
                "catalog_stale": False,
                "condition_date_stale": False,
            }
        return {
            "has_plan": True,
            "plan_id": plan.pk,
            "plan_version_no": plan.version_no,
            "plan_mode": plan.mode,
            "condition_stale": condition is None or plan.condition_version_id != condition.pk,
            "catalog_stale": plan.catalog_revision != CatalogState.current(),
            "condition_date_stale": condition is not None and condition.trip_date != self.trip_date,
            "plan_condition_version_no": plan.condition_version.version_no,
        }

    def is_startable(self) -> bool:
        status = self.plan_status()
        return (
            self.status == TripStatus.NOT_STARTED
            and status["has_plan"]
            and not status["condition_stale"]
            and not status["catalog_stale"]
            and not status["condition_date_stale"]
        )


class ConditionVersion(models.Model):
    """确认后的不可变条件版本。"""

    trip = models.ForeignKey(Trip, on_delete=models.CASCADE, related_name="conditions")
    version_no = models.PositiveIntegerField()
    origin = models.ForeignKey(Place, on_delete=models.PROTECT, related_name="+")
    # 确认时的行程日期：日期是不可变条件快照的一部分，不随 Trip 改日期而变
    trip_date = models.DateField(null=True, blank=True, verbose_name="确认时的行程日期")
    depart_sod = models.IntegerField(verbose_name="出发时刻（当日秒）")
    deadline_sod = models.IntegerField(verbose_name="返程截止（当日秒）")
    budget_cents = models.IntegerField(verbose_name="单人门票预算（分）")
    interest_tags = models.JSONField(default=list, blank=True)
    rest_intervals = models.JSONField(default=list, blank=True)
    rest_node_codes = models.JSONField(default=list, blank=True, verbose_name="固定休息地点")
    candidate_codes = models.JSONField(default=list, blank=True)
    must_visit_codes = models.JSONField(default=list, blank=True)
    reservation_statements = models.JSONField(default=dict, blank=True)
    confirmed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("trip", "version_no")]
        ordering = ["trip", "-version_no"]
        verbose_name = "确认条件版本"

    def __str__(self) -> str:
        return f"条件 v{self.version_no}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("条件版本确认后不可修改；变更请生成新版本。")
        super().save(*args, **kwargs)

    @property
    def reservation_date(self) -> str:
        return str((self.reservation_statements or {}).get("date", ""))

    @property
    def reserved_codes(self) -> list[str]:
        return list((self.reservation_statements or {}).get("places", []))


class PlanVersion(models.Model):
    """草稿或已采用的计划版本。只有 adopted 才代表当前计划。"""

    trip = models.ForeignKey(Trip, on_delete=models.CASCADE, related_name="plans")
    version_no = models.PositiveIntegerField()
    mode = models.CharField(max_length=16, choices=PlanMode.choices, default=PlanMode.INITIAL)
    kind = models.CharField(max_length=16, choices=PlanKind.choices, default=PlanKind.DRAFT)
    condition_version = models.ForeignKey(ConditionVersion, on_delete=models.PROTECT, related_name="plans")
    order = models.JSONField(default=list, blank=True, verbose_name="景点顺序")
    used_versions = models.JSONField(default=dict, blank=True)
    used_legs = models.JSONField(default=dict, blank=True)
    catalog_revision = models.PositiveIntegerField(default=0)
    result_snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("trip", "version_no")]
        ordering = ["trip", "-version_no"]
        verbose_name = "计划版本"

    def __str__(self) -> str:
        return f"计划 v{self.version_no}（{self.get_kind_display()}）"


class Preview(models.Model):
    """核算预览：绑定条件、执行、资料版本与启用状态依据；不覆盖当前采用计划。"""

    trip = models.ForeignKey(Trip, on_delete=models.CASCADE, related_name="previews")
    condition_version = models.ForeignKey(ConditionVersion, on_delete=models.PROTECT, related_name="previews")
    mode = models.CharField(max_length=16, choices=PlanMode.choices, default=PlanMode.INITIAL)
    order = models.JSONField(default=list, blank=True)
    trip_revision = models.PositiveIntegerField(default=0)
    catalog_revision = models.PositiveIntegerField(default=0)
    used_versions = models.JSONField(default=dict, blank=True)
    used_legs = models.JSONField(default=dict, blank=True)
    result_snapshot = models.JSONField(default=dict, blank=True)
    is_valid = models.BooleanField(default=True)
    invalid_reason = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "核算预览"

    def __str__(self) -> str:
        return f"预览 #{self.pk}"


class AssistantDraft(models.Model):
    """One draft per signed-in session and assistant entry point."""

    session = models.ForeignKey("sessions.Session", on_delete=models.CASCADE)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    slot = models.PositiveBigIntegerField()  # Trip ID; zero denotes the new-trip assistant.
    draft_version = models.PositiveBigIntegerField(default=0)
    state = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("session", "owner", "slot"), name="assistant_draft_slot")]


class IdempotencyRecord(models.Model):
    """易重复写入的请求标识：同 key 同载荷返回原结果，同 key 换载荷拒绝。"""

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="idempotency")
    scope = models.CharField(max_length=40)
    key = models.CharField(max_length=80)
    payload_hash = models.CharField(max_length=64)
    response_json = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("owner", "scope", "key")]
        ordering = ["-created_at"]
        verbose_name = "幂等记录"

    def __str__(self) -> str:
        return f"{self.scope}:{self.key}"


class SearchStatus(models.TextChoices):
    SUCCEEDED = "succeeded", "已生成可用方案"
    NO_FEASIBLE = "no_feasible", "预算内未发现可行方案"
    FAILED = "failed", "生成失败"


class SearchSource(models.TextChoices):
    MANUAL = "manual", "用户触发"
    DEVELOPMENT = "development", "开发验证"


#: 停止原因的中文含义（页面展示用；内部码继续保留可回查）
STOP_REASON_LABELS = {
    "budget_exhausted": "内部评价预算用尽",
    "generations_exhausted": "达到最大代数",
    "wall_clock_exhausted": "先触发时间上限（结果已保留，不代表评价用尽）",
    "population_exhausted": "内部评价预算小于初始种群，初始批次未走完",
}


class SearchRun(models.Model):
    """一次遗传算法生成请求对应一条运行记录。

    反馈修正、算法代际、内部评价和最终复核都不重复计为一次请求；
    运行详情与逐代摘要仅本人可见，管理员不额外开放他人私人截面。
    """

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="search_runs")
    trip = models.ForeignKey(Trip, on_delete=models.CASCADE, related_name="search_runs")
    kind = models.CharField(max_length=16, choices=PlanMode.choices, default=PlanMode.INITIAL)
    source = models.CharField(max_length=16, choices=SearchSource.choices, default=SearchSource.MANUAL)
    status = models.CharField(max_length=16, choices=SearchStatus.choices, default=SearchStatus.FAILED)
    condition_version = models.ForeignKey(
        ConditionVersion, on_delete=models.PROTECT, null=True, blank=True, related_name="search_runs"
    )
    plan_version = models.ForeignKey(
        PlanVersion, on_delete=models.PROTECT, null=True, blank=True, related_name="search_runs"
    )
    trip_revision = models.PositiveIntegerField(default=0, verbose_name="提交时的行程修订号")
    catalog_revision = models.PositiveIntegerField(default=0, verbose_name="提交时的资料修订号")
    snapshot_key = models.CharField(max_length=64, blank=True, verbose_name="快照指纹")
    # 本次实际搜索用的完整不可变输入（含节点/路段/执行截面与版本引用）；
    # 旧记录可能为空，页面必须标「历史依据缺失，无法重放」，不能回填当前资料伪造。
    input_snapshot = models.JSONField(default=dict, blank=True, verbose_name="完整搜索输入快照")
    used_versions = models.JSONField(default=dict, blank=True, verbose_name="实际引用的资料版本")
    used_legs = models.JSONField(default=dict, blank=True, verbose_name="实际引用的路段版本")
    params = models.JSONField(default=dict, blank=True, verbose_name="完整算法参数")
    seed = models.BigIntegerField(default=0, verbose_name="随机种子")
    algorithm_version = models.CharField(max_length=32, blank=True, verbose_name="算法版本")
    counts = models.JSONField(default=dict, blank=True, verbose_name="评价提交/核算/命中计数")
    best_order = models.JSONField(default=list, blank=True, verbose_name="最好路线")
    best_result = models.JSONField(default=dict, blank=True, verbose_name="最好路线核算结论或诊断")
    first_feasible_submission = models.IntegerField(null=True, blank=True, verbose_name="首次可行评价位置")
    history_best_key = models.JSONField(default=list, blank=True, verbose_name="历史最好目标")
    generations = models.JSONField(default=list, blank=True, verbose_name="逐代摘要")
    stop_reason = models.CharField(max_length=40, blank=True, verbose_name="停止原因")
    duration_ms = models.IntegerField(default=0, verbose_name="实测耗时（毫秒，非性能承诺）")
    failure_reason = models.CharField(max_length=200, blank=True, verbose_name="失败或过期原因")
    request_key = models.CharField(max_length=80, verbose_name="幂等标识")
    preview = models.OneToOneField(
        Preview, on_delete=models.SET_NULL, null=True, blank=True, related_name="search_run"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # 与幂等命名空间一致：幂等记录按 (owner, scope=ga:<trip>, key) 唯一，
        # 运行记录按 (owner, trip, request_key) 唯一；同一 key 用在另一个行程上不会冲突，
        # 也不会错误返回另一个行程的内容。
        unique_together = [("owner", "trip", "request_key")]
        ordering = ["-created_at", "-id"]
        verbose_name = "遗传算法运行"

    def __str__(self) -> str:
        return f"GA 运行 #{self.pk}（{self.get_status_display()}）"

    @property
    def submissions(self) -> int:
        return int((self.counts or {}).get("submissions", 0))

    @property
    def cache_hits(self) -> int:
        return int((self.counts or {}).get("cache_hits", 0))

    @property
    def has_replay_basis(self) -> bool:
        """是否保存了可重放的完整输入。"""

        return bool(self.input_snapshot)

    @property
    def stop_reason_label(self) -> str:
        """停止原因的中文含义；未知码原样回显，便于回查。"""

        if not self.stop_reason:
            return ""
        return STOP_REASON_LABELS.get(self.stop_reason, self.stop_reason)

    def summary_rows(self) -> list[dict]:
        """运行详情展示用的逐代摘要（原样读出，不做二次加工）。"""

        return list(self.generations or [])


# --------------------------------------------------------------------------- #
# T4：系统内 DeepSeek 接入
# --------------------------------------------------------------------------- #


class AiBatchKind(models.TextChoices):
    CLARIFY = "clarify", "需求澄清"
    INITIAL = "initial", "AI 辅助初始方案"
    REMAINING = "remaining", "AI 辅助剩余方案"
    SUGGESTION = "suggestion", "独立建议"


class AiBatchStatus(models.TextChoices):
    PROCESSING = "processing", "处理中（已占用额度，尚未落终态）"
    SUCCEEDED = "succeeded", "已生成可用候选"
    DEGRADED = "degraded", "退化纯 GA"
    FAILED = "failed", "生成失败"
    REJECTED = "rejected", "已拒绝或过期"


class AiPatchStatus(models.TextChoices):
    PENDING = "pending", "待用户确认"
    APPLIED = "applied", "已确认应用"
    STALE = "stale", "基线已过期"
    REJECTED = "rejected", "已取消"


#: 1 分 = 10 000 微元；内部一律用微元记账，汇总后才换成分显示
MICROS_PER_CENT = 10_000


class AiBudget(models.Model):
    """系统运行预算账本（单例）。与编码软件费用分离。

    内部用**微元**记账（微额不按每次整分取整，避免夸大 100 倍），
    对外暴露 `*_cents` 只读属性用于展示。额度入口是**同一个 SQLite 原子操作**：
    带条件的 UPDATE 保证并发不超额；每次预留/结算都绑定唯一调用 ID（见 `AiLedger`）。
    """

    budget_micros = models.BigIntegerField(default=1000 * MICROS_PER_CENT, verbose_name="系统预算（微元）")
    reserved_micros = models.BigIntegerField(default=0, verbose_name="已预留（微元）")
    spent_micros = models.BigIntegerField(default=0, verbose_name="已结算（微元）")
    price_version = models.CharField(max_length=40, blank=True, verbose_name="价格版本")
    price_source_date = models.CharField(max_length=20, blank=True, verbose_name="价格来源日期")
    input_micros_per_million = models.BigIntegerField(default=0)
    cached_input_micros_per_million = models.BigIntegerField(default=0)
    output_micros_per_million = models.BigIntegerField(default=0)
    price_source_note = models.CharField(max_length=200, blank=True, verbose_name="价格来源说明")
    model_id = models.CharField(max_length=60, blank=True, verbose_name="模型标识")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "系统预算账本"

    def __str__(self) -> str:
        return f"预算 {self.spent_cents}/{self.budget_cents} 分"

    # -- 展示用（由微元汇总换算，不落库） ---------------------------------- #
    @property
    def budget_cents(self) -> int:
        return int(self.budget_micros) // MICROS_PER_CENT

    @budget_cents.setter
    def budget_cents(self, value) -> None:
        self.budget_micros = int(value) * MICROS_PER_CENT

    @property
    def reserved_cents(self) -> int:
        return int(self.reserved_micros) // MICROS_PER_CENT

    @property
    def spent_cents(self) -> int:
        return int(self.spent_micros) // MICROS_PER_CENT

    @property
    def remaining_micros(self) -> int:
        return int(self.budget_micros) - int(self.reserved_micros) - int(self.spent_micros)

    @property
    def remaining_cents(self) -> int:
        return self.remaining_micros // MICROS_PER_CENT

    @property
    def price_configured(self) -> bool:
        return bool(self.price_version and self.price_source_date) and (
            self.input_micros_per_million > 0 or self.output_micros_per_million > 0
        )

    @classmethod
    def current(cls) -> "AiBudget":
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class AiLedgerStatus(models.TextChoices):
    RESERVED = "reserved", "已预留"
    SETTLED = "settled", "已结算"
    VOID = "void", "已释放"


class AiLedger(models.Model):
    """单次调用的额度账项：预留、结算与价格快照都绑定同一个调用 ID。

    结算用**原子 CAS**（`status='reserved'` → `'settled'`）保证幂等：
    同一个调用 ID 重复结算不会再次释放预留或再次扣费。
    """

    call_uid = models.CharField(max_length=64, unique=True, verbose_name="调用标识")
    stage = models.CharField(max_length=24, blank=True)
    status = models.CharField(max_length=12, choices=AiLedgerStatus.choices, default=AiLedgerStatus.RESERVED)
    reserved_micros = models.BigIntegerField(default=0)
    settled_micros = models.BigIntegerField(null=True, blank=True, verbose_name="结算微元（未知为 NULL）")
    # 价格快照：绑定该次调用，结算时不重读可变价表
    price_version = models.CharField(max_length=40, blank=True)
    price_source_date = models.CharField(max_length=20, blank=True)
    input_micros_per_million = models.BigIntegerField(default=0)
    cached_input_micros_per_million = models.BigIntegerField(default=0)
    output_micros_per_million = models.BigIntegerField(default=0)
    usage = models.JSONField(default=dict, blank=True)
    cost_basis = models.CharField(max_length=20, default="reserved", verbose_name="费用口径")
    note = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    settled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "调用额度账项"

    def __str__(self) -> str:
        return f"{self.call_uid[:12]}（{self.status}）"


class AiBatch(models.Model):
    """一条策略生成请求对应一个 AI 批次（并关联一个 GA 运行）。"""

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ai_batches")
    trip = models.ForeignKey(Trip, on_delete=models.CASCADE, related_name="ai_batches")
    kind = models.CharField(max_length=16, choices=AiBatchKind.choices)
    status = models.CharField(max_length=16, choices=AiBatchStatus.choices, default=AiBatchStatus.FAILED)
    condition_version = models.ForeignKey(
        ConditionVersion, on_delete=models.PROTECT, null=True, blank=True, related_name="ai_batches"
    )
    search_run = models.ForeignKey(
        SearchRun, on_delete=models.SET_NULL, null=True, blank=True, related_name="ai_batches"
    )
    trip_revision = models.PositiveIntegerField(default=0)
    catalog_revision = models.PositiveIntegerField(default=0)
    snapshot_key = models.CharField(max_length=64, blank=True)
    input_snapshot = models.JSONField(default=dict, blank=True, verbose_name="本次搜索输入快照")
    prompt_version = models.CharField(max_length=24, blank=True)
    model_id = models.CharField(max_length=60, blank=True)
    attempts = models.IntegerField(default=0, verbose_name="模型尝试次数")
    calculations = models.IntegerField(default=0, verbose_name="候选核算次数")
    candidates = models.JSONField(default=list, blank=True, verbose_name="候选与各自结论")
    derived_seeds = models.JSONField(default=list, blank=True, verbose_name="派生种子与来源")
    first_pass_stage = models.CharField(max_length=40, blank=True, verbose_name="首次通过阶段")
    degradation_reason = models.CharField(max_length=200, blank=True, verbose_name="退化原因")
    failure_reason = models.CharField(max_length=200, blank=True)
    budget_cents = models.IntegerField(default=0, verbose_name="本批次预估费用（分）")
    duration_ms = models.IntegerField(default=0)
    request_key = models.CharField(max_length=80)
    intent_digest = models.CharField(max_length=64, blank=True, verbose_name="请求意图指纹")
    basis = models.JSONField(default=dict, blank=True, verbose_name="调用前依据快照")
    response = models.JSONField(default=dict, blank=True, verbose_name="终态结果（幂等重放用）")
    timing = models.JSONField(default=dict, blank=True, verbose_name="各阶段实际耗时")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("owner", "trip", "request_key")]
        ordering = ["-created_at", "-id"]
        verbose_name = "AI 批次"

    def __str__(self) -> str:
        return f"AI 批次 #{self.pk}（{self.get_kind_display()}）"

    @property
    def live_calls(self) -> int:
        return self.calls.filter(source="live").count()

    @property
    def mock_calls(self) -> int:
        return self.calls.filter(source="mock").count()

    @property
    def source_label(self) -> str:
        live = self.live_calls
        mock = self.mock_calls
        if live and mock:
            return f"混合（live {live} / mock {mock}）"
        if live:
            return "live"
        if mock:
            return "mock"
        return "无调用"

    @property
    def usage_estimate_micros(self) -> int | None:
        """本批次按 usage 估算的微元合计。

        有任何一条调用用量未知（`settled_micros is None`）就返回 `None`：
        未知分量不能当成 0 汇总，也不冒充账户实扣。
        """

        rows = list(self.calls.values_list("settled_micros", flat=True))
        if not rows or any(item is None for item in rows):
            return None
        return sum(int(item) for item in rows)


class AiCall(models.Model):
    """一次模型调用的留痕：用量、费用、状态、耗时与来源。"""

    batch = models.ForeignKey(AiBatch, on_delete=models.CASCADE, related_name="calls")
    stage = models.CharField(max_length=24)
    attempt_no = models.IntegerField(default=1)
    model_id = models.CharField(max_length=60, blank=True)
    prompt_version = models.CharField(max_length=24, blank=True)
    request_excerpt = models.TextField(blank=True, verbose_name="请求摘要（已脱敏）")
    response_excerpt = models.TextField(blank=True, verbose_name="响应摘要（已脱敏、限长）")
    usage = models.JSONField(default=dict, blank=True)
    estimated_micros = models.BigIntegerField(default=0, verbose_name="预留（微元）")
    settled_micros = models.BigIntegerField(null=True, blank=True, verbose_name="usage 价格估算（微元，未知为 NULL）")
    cost_basis = models.CharField(max_length=20, blank=True, verbose_name="费用口径")
    call_uid = models.CharField(max_length=64, blank=True, verbose_name="账项调用标识")
    finish_reason = models.CharField(max_length=24, blank=True)
    truncated = models.BooleanField(default=False, verbose_name="响应是否被截断")
    status = models.CharField(max_length=24, default="ok")
    error_code = models.CharField(max_length=32, blank=True)
    duration_ms = models.IntegerField(default=0)
    source = models.CharField(max_length=8, default="mock", verbose_name="来源（mock/live）")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["batch_id", "attempt_no", "id"]
        verbose_name = "AI 调用"

    def __str__(self) -> str:
        return f"{self.stage}#{self.attempt_no}（{self.status}）"


class ConditionPatch(models.Model):
    """模型给出的待确认条件 patch；只有用户显式确认才可能被应用。"""

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="condition_patches")
    trip = models.ForeignKey(Trip, on_delete=models.CASCADE, related_name="condition_patches")
    batch = models.ForeignKey(AiBatch, on_delete=models.SET_NULL, null=True, blank=True, related_name="patches")
    base_condition_version = models.ForeignKey(
        ConditionVersion, on_delete=models.PROTECT, null=True, blank=True, related_name="condition_patches"
    )
    trip_revision = models.PositiveIntegerField(default=0)
    patch = models.JSONField(default=dict, blank=True)
    cleared = models.JSONField(default=list, blank=True)
    questions = models.JSONField(default=list, blank=True)
    reply = models.CharField(max_length=400, blank=True)
    diff_rows = models.JSONField(default=list, blank=True, verbose_name="差异卡（旧值/新值）")
    status = models.CharField(max_length=16, choices=AiPatchStatus.choices, default=AiPatchStatus.PENDING)
    applied_condition_version = models.ForeignKey(
        ConditionVersion, on_delete=models.SET_NULL, null=True, blank=True, related_name="applied_patches"
    )
    note = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "条件变更待确认"

    def __str__(self) -> str:
        return f"条件 patch #{self.pk}（{self.get_status_display()}）"

    @property
    def is_open(self) -> bool:
        return self.status == AiPatchStatus.PENDING


# --------------------------------------------------------------------------- #
# T5：请求级生成记录
# --------------------------------------------------------------------------- #


class GenerationOutcome(models.TextChoices):
    PROCESSING = "processing", "处理中"
    INPUT_ERROR = "input_error", "输入错误"
    SYSTEM_ERROR = "system_error", "系统/接口异常"
    GENERATION_FAILED = "generation_failed", "生成失败"
    NO_FEASIBLE = "no_feasible", "预算内未发现可行解"
    CONSTRAINT_FAILED = "constraint_failed", "约束未通过"
    PASSED = "passed", "校验通过"


class GenerationSource(models.TextChoices):
    MANUAL = "manual", "日常使用"
    DEVELOPMENT = "development", "开发验证"
    EXPERIMENT = "experiment", "固定验证"
    LEGACY = "legacy", "历史记录（覆盖不完整）"


class GenerationRequest(models.Model):
    """一次生成请求的记录：在**预检阶段**就写下终态，不依赖 SearchRun/AiBatch 是否创建。

    归并协议：AI＋GA 的 AiBatch + SearchRun 记在同一条上；
    同 key 同意图重投只算原请求；同 key 不同载荷拒绝且不覆盖原成功。
    """

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="generation_requests")
    trip = models.ForeignKey(Trip, on_delete=models.SET_NULL, null=True, blank=True, related_name="generation_requests")
    mode = models.CharField(max_length=16, choices=PlanMode.choices, default=PlanMode.INITIAL)
    source = models.CharField(max_length=16, choices=GenerationSource.choices, default=GenerationSource.MANUAL)
    status = models.CharField(max_length=24, choices=GenerationOutcome.choices, default=GenerationOutcome.PROCESSING)
    request_key = models.CharField(max_length=80)
    intent_digest = models.CharField(max_length=64, blank=True)
    error_code = models.CharField(max_length=32, blank=True)
    detail = models.JSONField(default=dict, blank=True)
    ai_batch = models.ForeignKey(AiBatch, on_delete=models.SET_NULL, null=True, blank=True, related_name="requests")
    search_run = models.ForeignKey(SearchRun, on_delete=models.SET_NULL, null=True, blank=True, related_name="requests")
    trip_revision = models.PositiveIntegerField(default=0)
    catalog_revision = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("owner", "trip", "request_key")]
        ordering = ["-created_at", "-id"]
        verbose_name = "生成请求"

    def __str__(self) -> str:
        return f"生成请求 #{self.pk}（{self.get_status_display()}）"

    @property
    def is_terminal(self) -> bool:
        return self.status != GenerationOutcome.PROCESSING

    @property
    def is_legacy(self) -> bool:
        return self.source == GenerationSource.LEGACY
