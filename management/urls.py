"""轻量化管理门户路由（/manage/）。"""

from __future__ import annotations

from django.urls import path

from . import views

app_name = "management"

urlpatterns = [
    path("", views.overview, name="overview"),
    path("places/", views.places, name="places"),
    path("places/new/", views.place_edit, name="place_create"),
    path("places/<int:place_id>/", views.place_edit, name="place_edit"),
    path("moderation/", views.moderation, name="moderation"),
    path("stats/", views.section_placeholder, {"section": "stats"}, name="stats"),
    path("experiments/", views.section_placeholder, {"section": "experiments"}, name="experiments"),
    path("users/", views.users, name="users"),
]
