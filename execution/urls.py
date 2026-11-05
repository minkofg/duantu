"""执行 URL。"""

from __future__ import annotations

from django.urls import path

from . import views

app_name = "execution"

urlpatterns = [
    path("trips/<int:pk>/adjust/", views.adjust, name="adjust"),
    path("trips/<int:pk>/map/", views.map_data, name="map_data"),
    path("trips/<int:pk>/quick/", views.quick_action, name="quick_action"),
    path("trips/<int:pk>/", views.detail, name="detail"),
    path("trips/<int:pk>/start/", views.start, name="start"),
    path("trips/<int:pk>/report/", views.report, name="report"),
    path("trips/<int:pk>/correct/", views.correct, name="correct"),
    path("trips/<int:pk>/finish/", views.finish, name="finish"),
    path("trips/<int:pk>/idem/<str:scope>/<str:key>/", views.idem, name="idem"),
]
