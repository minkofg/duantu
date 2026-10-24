"""账号后台：只注册本人资料，不开放行程私有数据。"""

from __future__ import annotations

from django.contrib import admin

from .models import Profile


@admin.register(Profile)
class ProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "nickname", "created_at")
    search_fields = ("user__username", "nickname")
