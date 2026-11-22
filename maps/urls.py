"""地图 URL。"""

from __future__ import annotations

from django.urls import path

from . import proxy, views

app_name = "maps"

urlpatterns = [
    path('preference/', views.preference, name='preference'),
    path('health/<str:provider>/', views.health, name='health'),
    path("status/", views.map_status_view, name="status"),
    # 兼容仍使用旧代理路径的已打开页面。
    path("_AMapService/<path:upstream>", proxy.service_host, name="service_host"),
    path("trips/<int:pk>/data/", views.trip_map_data, name="trip_map_data"),
    path("places/<str:code>/data/", views.place_map_data, name="place_map_data"),
    path("routes/<int:route_id>/data/", views.public_map_data, name="public_map_data"),
]
