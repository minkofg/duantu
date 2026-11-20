"""轻量化管理门户路由（/manage/）。"""

from __future__ import annotations

from django.urls import path

from . import carousel, views

app_name = "management"

urlpatterns = [
    path("", views.overview, name="overview"),
    path("home-carousel/", carousel.slide_list, name="home_slides"),
    path("home-carousel/new/", carousel.slide_image_form, name="home_slide_upload"),
    path("home-carousel/<int:pk>/", carousel.slide_settings, name="home_slide_settings"),
    path("home-carousel/<int:pk>/replace/", carousel.slide_image_form, name="home_slide_replace"),
    path("home-carousel/<int:pk>/delete/", carousel.slide_delete, name="home_slide_delete"),
    path("places/", views.places, name="places"),
    path("places/new/", views.place_edit, name="place_create"),
    path("places/<int:place_id>/", views.place_edit, name="place_edit"),
    path("routes/", views.routes, name="routes"),
    path("comments/", views.comments, name="comments"),
    path("moderation/", views.moderation, name="moderation"),
    path("stats/", views.stats, name="stats"),
    path("experiments/", views.experiments, name="experiments"),
    path("users/", views.users, name="users"),
    path("users/new/", views.user_create, name="user_create"),
    path("users/batch-delete/", views.user_batch_delete, name="user_batch_delete"),
    path("users/<int:user_id>/", views.user_edit, name="user_edit"),
    path("users/<int:user_id>/delete/", views.user_delete, name="user_delete"),
]
