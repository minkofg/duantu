"""执行、纠错与结束应用配置。"""

from __future__ import annotations

from django.apps import AppConfig


class ExecutionConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "execution"
    verbose_name = "执行与纠错"
