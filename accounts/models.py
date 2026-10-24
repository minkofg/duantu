"""账号扩展：本人昵称。认证本身使用 Django 内置用户与密码校验。"""

from __future__ import annotations

from django.conf import settings
from django.db import models


class Profile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="profile")
    nickname = models.CharField(max_length=40, blank=True, verbose_name="昵称")
    map_provider = models.CharField(max_length=8, default="amap", choices=[("amap", "高德地图"), ("baidu", "百度地图")], verbose_name="地图偏好")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "用户资料"

    def __str__(self) -> str:
        return self.nickname or self.user.get_username()

    @classmethod
    def for_user(cls, user) -> "Profile":
        profile, _ = cls.objects.get_or_create(user=user)
        return profile
