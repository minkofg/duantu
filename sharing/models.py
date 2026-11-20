"""T5 分享模型：公开副本、不可变公开版本、本人评论、审核日志。

与私人行程/执行分离：公开对象只保存**允许字段投影**，
源行程删除不级联破坏已生成的公开副本与他人的复制。
"""

from __future__ import annotations

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


class PublicStatus(models.TextChoices):
    PUBLISHED = "published", "已公开"
    WITHDRAWN = "withdrawn", "已撤回"
    HIDDEN = "hidden", "已被管理员下架"
    DELETED = "deleted", "已删除"


class OriginKind(models.TextChoices):
    SYNTHETIC = "synthetic", "合成数据"
    REAL = "real", "真实资料"


class CommentStatus(models.TextChoices):
    VISIBLE = "visible", "可见"
    HIDDEN = "hidden", "已被管理员隐藏"
    DELETED = "deleted", "作者已删除"


class PublicRoute(models.Model):
    """本人主动发布的公开路线；私人编辑不会自动同步到这里。"""

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="public_routes")
    # 源对象可空且不级联：删除源行程/计划不破坏公开副本与他人的复制
    source_trip = models.ForeignKey(
        "planning.Trip", on_delete=models.SET_NULL, null=True, blank=True, related_name="public_routes"
    )
    source_plan = models.ForeignKey(
        "planning.PlanVersion", on_delete=models.SET_NULL, null=True, blank=True, related_name="public_routes"
    )
    title = models.CharField(max_length=80)
    summary = models.TextField(blank=True, verbose_name="介绍")
    author_nickname = models.CharField(max_length=40, blank=True, verbose_name="公开昵称")
    sample_key = models.CharField(max_length=40, null=True, unique=True, editable=False)
    status = models.CharField(max_length=16, choices=PublicStatus.choices, default=PublicStatus.PUBLISHED)
    origin_kind = models.CharField(max_length=16, choices=OriginKind.choices, default=OriginKind.SYNTHETIC)
    dataset_note = models.CharField(max_length=120, blank=True, verbose_name="数据来源说明")
    revision = models.PositiveIntegerField(default=0, verbose_name="公开副本修订号")
    latest_version = models.ForeignKey(
        "PublicRouteVersion", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    published_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-published_at", "-id"]
        verbose_name = "公开路线"

    def __str__(self) -> str:
        return f"{self.title}（{self.get_status_display()}）"

    @property
    def is_visible(self) -> bool:
        return self.status == PublicStatus.PUBLISHED

    @property
    def is_active(self) -> bool:
        """活跃公开副本：发布中；撤回/下架/删除都算不活跃（不影响已生成的他人草稿）。"""

        return self.status == PublicStatus.PUBLISHED


class ImmutablePublicVersionQuerySet(models.QuerySet):
    """公开版本**一经创建即不可修改**：模型 save 与批量 update/delete 都拒绝。

    与 `catalog.PlaceVersion` 同一套约束思路；下线公开内容走「撤回 / 删除公开副本」的
    逻辑状态变更，不改写历史版本。
    """

    def update(self, **kwargs):
        raise ValidationError("公开版本一经创建即不可修改；更新请新增版本。")

    def delete(self):
        raise ValidationError("公开版本不提供物理删除；如需下线请撤回或删除公开副本。")


class PublicRouteVersion(models.Model):
    """不可变公开计划版本：每次发布/更新新增一条，已有版本不改写。"""

    objects = ImmutablePublicVersionQuerySet.as_manager()

    public_route = models.ForeignKey(PublicRoute, on_delete=models.CASCADE, related_name="versions")
    version_no = models.PositiveIntegerField()
    projection = models.JSONField(default=dict, verbose_name="允许字段投影")
    basis = models.JSONField(default=dict, verbose_name="发布依据（条件/资料/核算结论摘要）")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("public_route", "version_no")]
        ordering = ["-version_no", "-id"]
        verbose_name = "公开计划版本"

    def __str__(self) -> str:
        return f"公开版本 v{self.version_no}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError("公开版本一经创建即不可修改；更新请新增版本。")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("公开版本不提供物理删除；如需下线请撤回或删除公开副本。")


class PublicRouteComment(models.Model):
    """本人评论：归属按作者，不要求拥有路线；管理员隐藏后作者不能自行恢复公开。"""

    public_route = models.ForeignKey(PublicRoute, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="public_comments")
    body = models.TextField(max_length=1000)
    status = models.CharField(max_length=16, choices=CommentStatus.choices, default=CommentStatus.VISIBLE)
    revision = models.PositiveIntegerField(default=0)
    hidden_reason = models.CharField(max_length=200, blank=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        verbose_name = "公开路线评论"

    def __str__(self) -> str:
        return f"{self.author_id} 的评论（{self.get_status_display()}）"

    @property
    def is_public(self) -> bool:
        return self.status == CommentStatus.VISIBLE


class ReviewAction(models.TextChoices):
    TAKEDOWN_ROUTE = "takedown_route", "下架路线"
    HIDE_COMMENT = "hide_comment", "隐藏评论"
    DELETE_COMMENT = "delete_comment", "删除评论"
    HIDE_PLACE_REVIEW = "hide_place_review", "隐藏景点评价"


class ReviewLog(models.Model):
    """审核审计：只记录下架/隐藏与前后状态，不冒写内容。"""

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="review_logs",
    )
    target_type = models.CharField(max_length=24)
    target_id = models.PositiveIntegerField()
    action = models.CharField(max_length=24, choices=ReviewAction.choices)
    reason = models.CharField(max_length=200)
    before_status = models.CharField(max_length=16, blank=True)
    after_status = models.CharField(max_length=16, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "审核日志"

    def __str__(self) -> str:
        return f"{self.get_action_display()} #{self.target_id}"
