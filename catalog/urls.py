"""公共资料 URL：访客可浏览，维护走管理员后台。"""

from __future__ import annotations

from django.urls import path

from . import views

app_name = "catalog"

urlpatterns = [
    path("", views.place_list, name="place_list"),
    path("place/<str:code>/", views.place_detail, name="place_detail"),
]
