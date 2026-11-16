"""分享 URL。"""

from __future__ import annotations

from django.urls import path

from . import views

app_name = "sharing"

urlpatterns = [
    path("", views.public_list, name="public_list"),
    path("routes/<int:route_id>/", views.public_detail, name="public_detail"),
    path("routes/<int:route_id>/copy/", views.copy_route, name="copy_route"),
    path("copies/<int:trip_id>/", views.copy_result, name="copy_result"),
    path("routes/<int:route_id>/comment/", views.add_comment, name="add_comment"),
    path("mine/", views.my_routes, name="my_routes"),
    path("mine/comments/", views.my_comments, name="my_comments"),
    path("mine/comments/<int:comment_id>/edit/", views.edit_comment, name="edit_comment"),
    path("mine/comments/<int:comment_id>/delete/", views.delete_comment, name="delete_comment"),
    path("trips/<int:pk>/publish/", views.publish_preview, name="publish_preview"),
    path("trips/<int:pk>/publish/confirm/", views.publish, name="publish"),
    path("trips/<int:pk>/save-full-draft/", views.save_full_draft, name="save_full_draft"),
    path("mine/routes/<int:route_id>/", views.manage_route, name="manage_route"),
    path("mine/routes/<int:route_id>/update/", views.update_route, name="update_route"),
    path("mine/routes/<int:route_id>/withdraw/", views.withdraw, name="withdraw"),
    path("mine/routes/<int:route_id>/delete/", views.delete_public, name="delete_public"),
]
