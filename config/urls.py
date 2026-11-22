"""项目根 URL 配置。"""

from __future__ import annotations

from django.contrib import admin
from django.urls import include, path

from management.carousel import uploaded_image
from maps.config import SERVICE_HOST_PATH
from maps.proxy import service_host

from . import views

handler400 = "config.errors.bad_request"
handler403 = "config.errors.permission_denied"
handler404 = "config.errors.not_found"
handler500 = "config.errors.server_error"

admin.site.site_header = "短途旅行规划 · 管理后台"
admin.site.site_title = "短途旅行规划管理"
admin.site.index_title = "管理首页"
admin.site.index_template = "admin/management_index.html"

urlpatterns = [
    path("", views.home, name="home"),
    path("media/home-carousel/<str:filename>", uploaded_image, name="home_slide_image"),
    path("guide/", views.guide, name="guide"),
    path("accounts/", include("accounts.urls")),
    path("catalog/", include("catalog.urls")),
    path("planning/", include("planning.urls")),
    path("execution/", include("execution.urls")),
    path("share/", include("sharing.urls")),
    path(f"{SERVICE_HOST_PATH.removeprefix('/')}/<path:upstream>", service_host, name="amap_service_host"),
    path("maps/", include("maps.urls")),
    path("manage/", include("management.urls")),
    path("admin/", admin.site.urls),
]
