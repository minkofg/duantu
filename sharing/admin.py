"""公开内容后台：只做审核（下架/隐藏/删除）与只读回查，不以作者身份改写内容。

约束：
- 不注册可展开他人完整聊天/执行记录的界面；这里只暴露必要摘要；
- 审核动作只走下架/隐藏，并写 `ReviewLog`（actor、理由、前后状态、时间）；
- 批量动作走 `delete_queryset` 覆写，不绕过保护与审计。
"""

from __future__ import annotations

from django.contrib import admin, messages
from django.contrib.admin.helpers import ActionForm
from django import forms

from . import services
from .models import PublicRoute, PublicRouteComment, PublicRouteVersion, ReviewLog


class PublicRouteVersionInline(admin.TabularInline):
    model = PublicRouteVersion
    extra = 0
    can_delete = False
    fields = ("version_no", "created_at")
    readonly_fields = ("version_no", "created_at")

    def has_add_permission(self, request, obj=None) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False


class ReviewActionForm(ActionForm):
    reason = forms.CharField(label="审核理由", required=False, max_length=200,
        widget=forms.TextInput(attrs={"placeholder": "例如：广告引流、与路线无关", "maxlength": 200}))


class ModerationAdmin(admin.ModelAdmin):
    """Review through audited actions and keep the item detail read-only."""

    change_list_template = "admin/moderation_list.html"
    action_form = ReviewActionForm

    def review_reason(self, request, default=""):
        try:
            value = self.action_form.base_fields["reason"].clean(request.POST.get("reason", ""))
        except forms.ValidationError:
            self.message_user(request, "审核理由最多填写200个字。", level=messages.ERROR)
            return None
        return value or default

    def response_action(self, request, queryset):
        if self.review_reason(request) is None:
            return None
        return super().response_action(request, queryset)

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def has_review_permission(self, request) -> bool:
        return super().has_change_permission(request)


@admin.register(PublicRoute)
class PublicRouteAdmin(ModerationAdmin):
    list_display = ("id", "title", "author_nickname", "status", "origin_kind", "revision", "published_at")
    list_filter = ("status", "origin_kind")
    search_fields = ("title", "author_nickname")
    inlines = [PublicRouteVersionInline]
    actions = ["takedown_selected"]

    @admin.action(permissions=["review"], description="下架选中的公开路线")
    def takedown_selected(self, request, queryset):
        reason = self.review_reason(request, "管理员批量下架")
        if reason is None:
            return
        done = 0
        for route in list(queryset):
            try:
                services.review_takedown_route(actor=request.user, route=route, reason=reason)
                done += 1
            except Exception as exc:  # noqa: BLE001 - 逐个处理，失败不中断
                self.message_user(request, f"#{route.pk} 下架失败：{exc}", level=messages.ERROR)
        if done:
            self.message_user(request, f"已下架 {done} 条公开路线，并写入审核日志。", level=messages.SUCCESS)

    def delete_queryset(self, request, queryset):
        # 批量删除同样不物理删除，改为下架并留审计
        self.takedown_selected(request, queryset)


@admin.register(PublicRouteComment)
class PublicRouteCommentAdmin(ModerationAdmin):
    list_display = ("id", "public_route", "author", "status", "created_at", "edited_at")
    list_filter = ("status",)
    search_fields = ("body",)
    actions = ["hide_selected", "delete_selected_logically"]

    @admin.action(permissions=["review"], description="隐藏选中的评论")
    def hide_selected(self, request, queryset):
        reason = self.review_reason(request, "管理员批量隐藏")
        if reason is None:
            return
        done = 0
        for comment in list(queryset):
            try:
                services.review_hide_comment(
                    actor=request.user, comment=comment, reason=reason, delete=False
                )
                done += 1
            except Exception as exc:  # noqa: BLE001
                self.message_user(request, f"#{comment.pk} 隐藏失败：{exc}", level=messages.ERROR)
        if done:
            self.message_user(request, f"已隐藏 {done} 条评论，并写入审核日志。", level=messages.SUCCESS)

    @admin.action(permissions=["review"], description="删除选中的评论")
    def delete_selected_logically(self, request, queryset):
        reason = self.review_reason(request, "管理员批量删除")
        if reason is None:
            return
        done = 0
        for comment in list(queryset):
            try:
                services.review_hide_comment(
                    actor=request.user, comment=comment, reason=reason, delete=True
                )
                done += 1
            except Exception as exc:  # noqa: BLE001
                self.message_user(request, f"#{comment.pk} 删除失败：{exc}", level=messages.ERROR)
        if done:
            self.message_user(request, f"已逻辑删除 {done} 条评论，并写入审核日志。", level=messages.SUCCESS)

    def delete_queryset(self, request, queryset):
        self.delete_selected_logically(request, queryset)


@admin.register(PublicRouteVersion)
class PublicRouteVersionAdmin(admin.ModelAdmin):
    list_display = ("id", "public_route", "version_no", "created_at")
    search_fields = ("public_route__title",)
    readonly_fields = ("public_route", "version_no", "projection", "basis", "created_at")

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        # 公开版本不可改写；删除请走本人删除公开副本（逻辑删除）
        return False


@admin.register(ReviewLog)
class ReviewLogAdmin(admin.ModelAdmin):
    list_display = ("id", "actor", "target_type", "target_id", "action", "reason", "created_at")
    list_filter = ("action", "target_type")
    readonly_fields = ("actor", "target_type", "target_id", "action", "reason", "before_status", "after_status", "created_at")

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False
