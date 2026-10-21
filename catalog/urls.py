"""公共资料 URL：访客可浏览，维护走管理员后台。"""

from __future__ import annotations

from django.urls import path

from . import views

app_name = "catalog"

urlpatterns = [
    path("", views.place_list, name="place_list"),
    path("suggest/", views.place_suggest, name="place_suggest"),
    path("place/<str:code>/", views.place_detail, name="place_detail"),
    path("place/<str:code>/reviews/", views.add_review, name="add_review"),
    path("place/<str:code>/reviews/<int:review_id>/edit/", views.edit_review, name="edit_review"),
    path("place/<str:code>/reviews/<int:review_id>/delete/", views.delete_review, name="delete_review"),
]
