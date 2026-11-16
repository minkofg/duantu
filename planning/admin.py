"""规划后台：只注册**请求级统计**记录，不注册任何私有行程数据。

私有行程、条件版本、计划版本、预览与幂等记录都不进入 admin，
避免超级用户从后台任意改写他人行程或实际记录。
生成请求记录只读（无新增、无修改、无删除），用于必要的统计回查。
"""

from __future__ import annotations

from django.contrib import admin

from .models import GenerationRequest


@admin.register(GenerationRequest)
class GenerationRequestAdmin(admin.ModelAdmin):
    list_display = ("id", "created_at", "owner", "mode", "source", "status", "error_code", "trip_id")
    list_filter = ("mode", "source", "status")
    search_fields = ("request_key", "error_code")
    readonly_fields = (
        "owner",
        "trip",
        "mode",
        "source",
        "status",
        "request_key",
        "intent_digest",
        "error_code",
        "detail",
        "ai_batch",
        "search_run",
        "trip_revision",
        "catalog_revision",
        "created_at",
    )

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False
