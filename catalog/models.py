"""公共资料：标签、景点/起点身份、不可变资料版本、有向路段与 catalog revision。

不变量：
- `Place` 持有稳定身份与当前启用状态；票价、开放时间等随 `PlaceVersion` 版本化。
- `PlaceVersion` / `TransportLeg` 一经创建即不可修改；被引用时不可删除。
- 任何**真实**资料变化都会推进 `CatalogState.revision`，且与资料更新同一事务；
  无变化的保存与重复导入不虚增 revision。
- 已被行程/计划引用的景点不得把稳定编码或类型改成另一个身份。
"""

from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction

from . import maintenance


class ValueStatus(models.TextChoices):
    KNOWN = "known", "已知"
    UNKNOWN = "unknown", "未知"
    NOT_APPLICABLE = "not_applicable", "不适用"


class PlaceKind(models.TextChoices):
    ORIGIN = "origin", "预设起点"
    ATTRACTION = "attraction", "景点"


class VerificationStatus(models.TextChoices):
    """资料集的身份：合成夹具可用；待核实不可规划；已核实可用于正式核算。"""

    SYNTHETIC_FIXTURE = "synthetic_fixture", "合成夹具（当前闭环）"
    PENDING = "pending_verification", "待核实（不可规划）"
    VERIFIED = "verified", "已核实"


class CoordinateStatus(models.TextChoices):
    UNKNOWN = "unknown", "坐标未知"
    VERIFIED = "verified", "坐标已核实"


class DurationSourceKind(models.TextChoices):
    """游览时长的来源类型：人工工程参数不得冒称官方实测。"""

    UNKNOWN = "unknown", "未知"
    OFFICIAL_MEASURED = "official_measured", "官方实测"
    ENGINEERING_PARAMETER = "engineering_parameter", "人工工程参数"
    SYNTHETIC_FIXTURE = "synthetic_fixture", "合成夹具参数"


class CatalogDataset(models.Model):
    """数据集身份：来源、核验日期、许可引用与是否可规划。

    真实名录与合成夹具各自独立命名空间（`key` 唯一 + `Place.is_synthetic`），不得混用。
    """

    key = models.CharField(max_length=80, unique=True, verbose_name="数据集标识")
    title = models.CharField(max_length=200, verbose_name="数据集名称")
    scope = models.TextField(blank=True, verbose_name="覆盖范围/口径说明")
    source_url = models.URLField(max_length=400, blank=True, verbose_name="来源链接")
    source_date = models.DateField(null=True, blank=True, verbose_name="来源日期")
    checked_at = models.DateField(null=True, blank=True, verbose_name="核验日期")
    license_reference = models.CharField(max_length=200, blank=True, verbose_name="许可/引用说明")
    is_synthetic = models.BooleanField(default=False, verbose_name="合成数据")
    planning_ready = models.BooleanField(default=False, verbose_name="可用于规划")
    source_metadata = models.JSONField(default=dict, blank=True, verbose_name="来源元数据")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["key"]
        verbose_name = "数据集"

    def __str__(self) -> str:
        return f"{self.title}（{self.key}）"

    def save(self, *args, **kwargs):
        changed = maintenance.row_differs(self)
        super().save(*args, **kwargs)
        if changed:
            maintenance.note_change(f"dataset:{self.key}")


class Tag(models.Model):
    # 允许中文分类词（如“历史”“自然”）作为稳定标识；不用 SlugField 以免表单校验拒绝中文。
    slug = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=50)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["slug"]
        verbose_name = "兴趣标签"

    def __str__(self) -> str:
        return self.name

    def save(self, *args, **kwargs):
        changed = maintenance.row_differs(self)
        super().save(*args, **kwargs)
        if changed:
            maintenance.note_change(f"tag:{self.slug}")

    def delete(self, *args, **kwargs):
        slug = self.slug
        super().delete(*args, **kwargs)
        maintenance.note_change(f"tag-deleted:{slug}")


class Place(models.Model):
    """稳定身份 + 当前启用状态；资料数据在 PlaceVersion 中版本化。"""

    code = models.CharField(max_length=40, unique=True, verbose_name="稳定身份编码")
    name = models.CharField(max_length=80, verbose_name="名称")
    kind = models.CharField(max_length=16, choices=PlaceKind.choices, verbose_name="类型")
    address = models.CharField(max_length=200, blank=True, default="", verbose_name="地址")
    summary = models.CharField(max_length=200, blank=True, verbose_name="简介")
    is_enabled = models.BooleanField(default=True, verbose_name="当前启用")
    is_synthetic = models.BooleanField(default=True, verbose_name="合成数据")
    dataset = models.ForeignKey(
        CatalogDataset, on_delete=models.PROTECT, null=True, blank=True, related_name="places",
        verbose_name="所属数据集",
    )
    verification_status = models.CharField(
        max_length=32, choices=VerificationStatus.choices,
        default=VerificationStatus.SYNTHETIC_FIXTURE, verbose_name="核实状态",
    )
    planning_allowed = models.BooleanField(default=True, verbose_name="可用于正式核算")
    latitude = models.FloatField(null=True, blank=True, verbose_name="纬度")
    longitude = models.FloatField(null=True, blank=True, verbose_name="经度")
    coordinate_status = models.CharField(
        max_length=16, choices=CoordinateStatus.choices,
        default=CoordinateStatus.UNKNOWN, verbose_name="坐标状态",
    )
    coordinate_source_name = models.CharField(max_length=120, blank=True, verbose_name="坐标来源")
    coordinate_source_url = models.URLField(max_length=400, blank=True, verbose_name="坐标来源链接")
    coordinate_source_date = models.DateField(null=True, blank=True, verbose_name="坐标来源日期")
    tags = models.ManyToManyField(Tag, blank=True, related_name="places", verbose_name="兴趣标签")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["code"]
        verbose_name = "景点/起点"

    def __str__(self) -> str:
        return f"{self.name}（{self.code}）"

    @property
    def is_origin(self) -> bool:
        return self.kind == PlaceKind.ORIGIN

    def latest_version(self) -> "PlaceVersion | None":
        return self.versions.order_by("-version_no").first()

    def version_by_id(self, version_id: int | str | None) -> "PlaceVersion | None":
        if version_id in (None, ""):
            return None
        return self.versions.filter(pk=int(version_id)).first()

    def latest_leg_to(self, target: "Place") -> "TransportLeg | None":
        return TransportLeg.objects.filter(from_place=self, to_place=target).order_by("-version_no").first()

    def is_referenced(self, code: str | None = None) -> bool:
        """是否已被行程、计划、预览、冻结执行、搜索/AI 快照或公开版本引用。

        改稳定身份时要用**旧编码**判断，否则检查的是新编码，保护形同虚设。
        """

        from planning.models import AiBatch, PlanVersion, Preview, SearchRun, Trip
        from sharing.models import PublicRouteVersion

        code = code or self.code
        for plan in PlanVersion.objects.all():
            if code in (plan.order or []) or code in (plan.used_versions or {}):
                return True
        for preview in Preview.objects.all():
            if code in (preview.order or []) or code in (preview.used_versions or {}):
                return True
        for trip in Trip.objects.all():
            if code in (trip.frozen_versions or {}):
                return True
            if trip.current_activity_place_id == self.pk or trip.reported_location_id == self.pk:
                return True
        # T5：搜索运行与 AI 批次的持久快照也算引用
        for run in SearchRun.objects.all():
            if code in (run.used_versions or {}):
                return True
            snapshot = run.input_snapshot or {}
            if code in (snapshot.get("used_versions") or {}):
                return True
            if code in (snapshot.get("searchable_ids") or []) or code in (snapshot.get("candidate_ids") or []):
                return True
        for batch in AiBatch.objects.all():
            snapshot = batch.input_snapshot or {}
            if code in (snapshot.get("searchable_ids") or []) or code in (snapshot.get("candidate_ids") or []):
                return True
            if code in (snapshot.get("used_versions") or {}):
                return True
        # T5：已发布的公开版本引用该景点（投影的景点编码，或 basis 里的精确资料依据）
        for version in PublicRouteVersion.objects.all():
            for stop in (version.projection or {}).get("stops") or []:
                if str(stop.get("code")) == code:
                    return True
            if code in ((version.basis or {}).get("used_versions") or {}):
                return True
        return False

    def save(self, *args, **kwargs):
        previous = maintenance.old_row(self)
        if previous is not None and self.is_referenced(previous.get("code")):
            if previous.get("code") != self.code:
                raise ValidationError("该景点已被行程或计划引用，不能把稳定身份编码改成另一个身份。")
            if previous.get("kind") != self.kind:
                raise ValidationError("该景点已被引用，不能把类型改成另一种身份。")
        changed = maintenance.row_differs(self)
        super().save(*args, **kwargs)
        if changed:
            maintenance.note_change(f"place:{self.code}")

    def delete(self, *args, **kwargs):
        if self.is_referenced():
            raise ValidationError("该景点已被行程或计划引用，不能删除；如需停用请单独取消“当前启用”。")
        referenced_versions = [version for version in self.versions.all() if version.referenced_by()]
        if referenced_versions:
            raise ValidationError("该景点仍有被引用的资料版本，不能删除。")
        self.versions.all().delete()
        self.tags.clear()
        super().delete(*args, **kwargs)
        maintenance.note_change(f"place-deleted:{self.code}")


class PlaceVersion(models.Model):
    """不可变资料版本。更新 = 新建版本，绝不修改既有行。"""

    place = models.ForeignKey(Place, on_delete=models.PROTECT, related_name="versions")
    version_no = models.PositiveIntegerField(verbose_name="版本号")
    source_metadata = models.JSONField(default=dict, blank=True, verbose_name="来源字段与待确认信息")

    ticket_status = models.CharField(max_length=16, choices=ValueStatus.choices, default=ValueStatus.NOT_APPLICABLE)
    ticket_cents = models.IntegerField(null=True, blank=True)

    duration_status = models.CharField(max_length=16, choices=ValueStatus.choices, default=ValueStatus.NOT_APPLICABLE)
    visit_duration_seconds = models.IntegerField(null=True, blank=True)

    window_status = models.CharField(max_length=16, choices=ValueStatus.choices, default=ValueStatus.NOT_APPLICABLE)
    open_windows = models.JSONField(default=list, blank=True, verbose_name="开放窗口 [[起,止], ...]")

    requires_reservation = models.BooleanField(default=False, verbose_name="要求预约")
    rest_allowed = models.BooleanField(default=False, verbose_name="允许安排休息")
    #: 上面两个布尔值**只有在对应状态为 known 时才可信**；unknown 表示尚未核实，
    #: 不能当成「确实不需要预约 / 确实禁止休息」。
    requires_reservation_status = models.CharField(
        max_length=16, choices=ValueStatus.choices, default=ValueStatus.UNKNOWN,
        verbose_name="预约要求核实状态",
    )
    rest_allowed_status = models.CharField(
        max_length=16, choices=ValueStatus.choices, default=ValueStatus.UNKNOWN,
        verbose_name="休息规则核实状态",
    )
    duration_source_kind = models.CharField(
        max_length=24, choices=DurationSourceKind.choices, default=DurationSourceKind.UNKNOWN,
        verbose_name="游览时长来源类型",
    )
    #: 闭馆/停开日期规则：{"weekday_closed": [1..7], "closed_dates": ["YYYY-MM-DD"], "note": ""}
    closure_rules = models.JSONField(default=dict, blank=True, verbose_name="闭馆/停开日期规则")
    last_entry_sod = models.IntegerField(null=True, blank=True, verbose_name="最晚入园（当日秒）")
    entry_window_start_sod = models.IntegerField(null=True, blank=True)
    entry_window_end_sod = models.IntegerField(null=True, blank=True)

    source_name = models.CharField(max_length=120, blank=True, verbose_name="来源名称")
    source_note = models.CharField(max_length=200, blank=True, verbose_name="来源说明")
    source_date = models.DateField(null=True, blank=True, verbose_name="来源日期")
    unit_note = models.CharField(
        max_length=120,
        default="金额整数分；时长整数秒；时刻当日整数秒；区间半开 [start, end)",
        verbose_name="单位口径",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("place", "version_no")]
        ordering = ["place__code", "version_no"]
        verbose_name = "资料版本"

    def __str__(self) -> str:
        return f"{self.place.code} v{self.version_no}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("资料版本一经创建即不可修改；更新请建立新版本。")
        super().save(*args, **kwargs)
        maintenance.note_change(f"place-version:{self.place.code}:v{self.version_no}")

    def delete(self, *args, **kwargs):
        refs = self.referenced_by()
        if refs:
            raise ValidationError("该资料版本已被引用，不能删除：" + "、".join(refs))
        code = self.place.code
        super().delete(*args, **kwargs)
        maintenance.note_change(f"place-version-deleted:{code}")

    def referenced_by(self) -> list[str]:
        """列出引用本版本的行程计划/预览/执行冻结/搜索与 AI 快照/**全部公开历史版本**。

        未引用才允许删除。公开版本优先按 `basis.used_versions` 精确比对；
        旧格式的公开版本 basis 里可能没有该字段，此时按投影里的「景点编码 + 版本号」
        精确回查，所以不会误伤同一景点的其他版本，也不会漏掉被新版本取代的历史版本。
        """

        from planning.models import AiBatch, PlanVersion, Preview, SearchRun, Trip
        from sharing.models import PublicRouteVersion

        refs: list[str] = []
        target = str(self.pk)
        code = self.place.code
        for plan in PlanVersion.objects.all():
            if target in {str(value) for value in (plan.used_versions or {}).values()}:
                refs.append(f"计划版本 #{plan.pk}")
        for preview in Preview.objects.all():
            if target in {str(value) for value in (preview.used_versions or {}).values()}:
                refs.append(f"预览 #{preview.pk}")
        for trip in Trip.objects.all():
            if target in {str(value) for value in (trip.frozen_versions or {}).values()}:
                refs.append(f"行程 #{trip.pk}（执行中冻结）")
        # T5：搜索运行与 AI 批次的持久快照也算引用（私有源删掉后仍然保护）
        for run in SearchRun.objects.all():
            if target in {str(value) for value in (run.used_versions or {}).values()}:
                refs.append(f"搜索运行 #{run.pk}")
                continue
            snapshot = run.input_snapshot or {}
            if target in {str(value) for value in (snapshot.get("used_versions") or {}).values()}:
                refs.append(f"搜索运行 #{run.pk}（输入快照）")
        for batch in AiBatch.objects.all():
            snapshot = batch.input_snapshot or {}
            if target in {str(value) for value in (snapshot.get("used_versions") or {}).values()}:
                refs.append(f"AI 批次 #{batch.pk}（输入快照）")
        # T5：全部公开历史版本（含已被更新版本取代的）都算引用
        for version in PublicRouteVersion.objects.all():
            basis_used = {str(value) for value in ((version.basis or {}).get("used_versions") or {}).values()}
            if target in basis_used:
                refs.append(f"公开版本 #{version.pk}（v{version.version_no}）")
                continue
            for stop in (version.projection or {}).get("stops") or []:
                if str(stop.get("code")) != code:
                    continue
                if str(stop.get("version_no")) == str(self.version_no):
                    refs.append(f"公开版本 #{version.pk}（v{version.version_no}）")
                    break
        return refs


class TransportLeg(models.Model):
    """有向路段（不可变版本）。正反两个方向分别提供。"""

    from_place = models.ForeignKey(Place, on_delete=models.PROTECT, related_name="legs_from")
    to_place = models.ForeignKey(Place, on_delete=models.PROTECT, related_name="legs_to")
    version_no = models.PositiveIntegerField(default=1)
    distance_m = models.PositiveIntegerField(null=True, blank=True, verbose_name="路段距离（米）")
    seconds = models.PositiveIntegerField(verbose_name="耗时（整数秒）")
    source_name = models.CharField(max_length=120, blank=True, verbose_name="来源名称")
    source_note = models.CharField(max_length=200, blank=True, verbose_name="来源说明")
    source_date = models.DateField(null=True, blank=True, verbose_name="来源日期")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("from_place", "to_place", "version_no")]
        ordering = ["from_place__code", "to_place__code", "version_no"]
        verbose_name = "有向路段"

    def __str__(self) -> str:
        return f"{self.from_place.code}->{self.to_place.code} v{self.version_no}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("路段版本一经创建即不可修改；更新请建立新版本。")
        super().save(*args, **kwargs)
        maintenance.note_change(f"leg:{self.from_place.code}->{self.to_place.code}")

    def delete(self, *args, **kwargs):
        refs = self.referenced_by()
        if refs:
            raise ValidationError("该路段版本已被引用，不能删除：" + "、".join(refs))
        key = f"{self.from_place.code}->{self.to_place.code}"
        super().delete(*args, **kwargs)
        maintenance.note_change(f"leg-deleted:{key}")

    def referenced_by(self) -> list[str]:
        """列出引用本路段版本的计划/预览/执行冻结/搜索与 AI 快照/全部公开历史版本。

        公开版本按 `basis.used_legs` **精确**比对（投影不保存路段版本号，不做模糊推断）。
        """

        from planning.models import AiBatch, PlanVersion, Preview, SearchRun, Trip
        from sharing.models import PublicRouteVersion

        refs: list[str] = []
        target = str(self.pk)
        for plan in PlanVersion.objects.all():
            if target in {str(value) for value in (plan.used_legs or {}).values()}:
                refs.append(f"计划版本 #{plan.pk}")
        for preview in Preview.objects.all():
            if target in {str(value) for value in (preview.used_legs or {}).values()}:
                refs.append(f"预览 #{preview.pk}")
        for trip in Trip.objects.all():
            if target in {str(value) for value in (trip.frozen_legs or {}).values()}:
                refs.append(f"行程 #{trip.pk}（执行中冻结）")
        for run in SearchRun.objects.all():
            if target in {str(value) for value in (run.used_legs or {}).values()}:
                refs.append(f"搜索运行 #{run.pk}")
                continue
            snapshot = run.input_snapshot or {}
            if target in {str(value) for value in (snapshot.get("used_legs") or {}).values()}:
                refs.append(f"搜索运行 #{run.pk}（输入快照）")
        for batch in AiBatch.objects.all():
            snapshot = batch.input_snapshot or {}
            if target in {str(value) for value in (snapshot.get("used_legs") or {}).values()}:
                refs.append(f"AI 批次 #{batch.pk}（输入快照）")
        for version in PublicRouteVersion.objects.all():
            basis_used = {str(value) for value in ((version.basis or {}).get("used_legs") or {}).values()}
            if target in basis_used:
                refs.append(f"公开版本 #{version.pk}（v{version.version_no}）")
        return refs


def set_place_tags(place: Place, tags) -> bool:
    """按集合比较后再写 M2M；只有真实变化才推进 revision。清空标签同样计入。"""

    desired = sorted({tag.pk for tag in tags})
    current = sorted(place.tags.values_list("pk", flat=True))
    if desired == current:
        return False
    place.tags.set(tags)
    maintenance.note_change(f"place-tags:{place.code}")
    return True


class CatalogState(models.Model):
    """单例：公共资料修订号。

    只表示“公共资料被维护过”，**不代表已经核实的真实资料变化**；
    任何资料写入（含标签、启用状态、版本、路段）都会推进它，用于检测并行更新。
    """

    revision = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "公共资料修订号"

    def __str__(self) -> str:
        return f"catalog revision {self.revision}"

    @classmethod
    def current(cls) -> int:
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj.revision

    @classmethod
    def bump(cls) -> int:
        with transaction.atomic():
            cls.objects.get_or_create(pk=1)
            cls.objects.filter(pk=1).update(revision=models.F("revision") + 1)
        return cls.objects.get(pk=1).revision


class ReviewStatus(models.TextChoices):
    VISIBLE = "visible", "可见"
    HIDDEN = "hidden", "已被管理员隐藏"
    DELETED = "deleted", "作者已删除"


class PlaceReview(models.Model):
    """景点纯文字评价：独立于资料版本与路线核算，不设星级/评分。"""

    place = models.ForeignKey(
        Place,
        on_delete=models.CASCADE,
        related_name="reviews",
        verbose_name="景点",
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="place_reviews",
        verbose_name="作者",
    )
    body = models.TextField(max_length=1000, verbose_name="评价内容")
    status = models.CharField(
        max_length=16,
        choices=ReviewStatus.choices,
        default=ReviewStatus.VISIBLE,
        verbose_name="状态",
    )
    revision = models.PositiveIntegerField(default=0, verbose_name="修订号")
    hidden_reason = models.CharField(max_length=200, blank=True, verbose_name="隐藏理由")
    edited_at = models.DateTimeField(null=True, blank=True, verbose_name="编辑时间")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["place", "status", "-created_at", "-id"], name="catalog_rev_place_stat_idx"),
        ]
        verbose_name = "景点评价"
        verbose_name_plural = "景点评价"

    def __str__(self) -> str:
        return f"{self.place.code} 评价 #{self.pk}（{self.get_status_display()}）"

    @property
    def is_public(self) -> bool:
        return self.status == ReviewStatus.VISIBLE
