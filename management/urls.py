"""轻量化管理门户路由（/manage/）。"""

from __future__ import annotations

from django.urls import path

from . import views

app_name = "management"

urlpatterns = [
    path("", views.overview, name="overview"),
    path("places/", views.section_placeholder, {"section": "places"}, name="places"),
    path("moderation/", views.section_placeholder, {"section": "moderation"}, name="moderation"),
    path("stats/", views.section_placeholder, {"section": "stats"}, name="stats"),
    path("experiments/", views.section_placeholder, {"section": "experiments"}, name="experiments"),
    path("users/", views.section_placeholder, {"section": "users"}, name="users"),
]
