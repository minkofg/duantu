"""条件与人工规划应用配置。"""

from __future__ import annotations

from django.apps import AppConfig


class PlanningConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "planning"
    verbose_name = "条件与人工规划"
