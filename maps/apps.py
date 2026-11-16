"""地图应用配置。"""

from __future__ import annotations

from django.apps import AppConfig


class MapsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "maps"
    verbose_name = "地图适配"
