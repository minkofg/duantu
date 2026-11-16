"""规划 URL。"""

from __future__ import annotations

from django.urls import path

from . import assistant_views, stats_views, views, guided_views, validation_views, multiday_views

app_name = "planning"

urlpatterns = [
    path("multiday/new/", multiday_views.create, name="multiday_create"),
    path("multiday/<int:pk>/", multiday_views.detail, name="multiday_detail"),
    path("multiday/<int:pk>/use/", multiday_views.adopt, name="multiday_adopt"),
    path("multiday/<int:pk>/delete/", multiday_views.delete, name="multiday_delete"),
    path("assistant/", assistant_views.assistant, name="assistant"),
    path("assistant/<int:pk>/", assistant_views.assistant, name="assistant_trip"),
    path("assistant/<int:pk>/preview/", assistant_views.staged_result, name="assistant_preview"),
    path("assistant/<int:pk>/map/", assistant_views.staged_map, name="assistant_map"),
    path("plan/<int:pk>/use/", guided_views.adopt, name="guided_adopt"),
    path("plan/<int:pk>/map/", guided_views.map_data, name="guided_map"),
    path("plan/", guided_views.plan, name="guided_plan"),
    path("plan/<int:pk>/", guided_views.plan, name="guided_edit"),
    path("plan/<int:pk>/result/", guided_views.result, name="guided_result"),
    path("stats/validation/", validation_views.index, name="validation_index"),
    path("stats/validation/<str:batch_id>/", validation_views.detail, name="validation_detail"),
    path("stats/", stats_views.stats_dashboard, name="stats_dashboard"),
    path("stats/requests/<int:request_id>/", stats_views.request_summary, name="request_summary"),
    path("candidates/", views.candidates, name="candidates"),
    path("trips/", views.trip_list, name="trip_list"),
    path("trips/new/", views.trip_create, name="trip_create"),
    path("trips/<int:pk>/", views.trip_detail, name="trip_detail"),
    path("trips/<int:pk>/basics/", views.update_basics, name="update_basics"),
    path("trips/<int:pk>/conditions/review/", views.review_conditions, name="review_conditions"),
    path("trips/<int:pk>/conditions/", views.confirm_conditions, name="confirm_conditions"),
    path("trips/<int:pk>/catalog-diff/", views.catalog_diff, name="catalog_diff"),
    path("trips/<int:pk>/ga-search/", views.ga_search, name="ga_search"),
    path("trips/<int:pk>/ai/clarify/", views.ai_clarify, name="ai_clarify"),
    path("trips/<int:pk>/ai/patches/<int:patch_id>/", views.ai_patch_detail, name="ai_patch_detail"),
    path("trips/<int:pk>/ai/patches/<int:patch_id>/apply/", views.ai_patch_apply, name="ai_patch_apply"),
    path("trips/<int:pk>/ai/search/", views.ai_search, name="ai_search"),
    path("trips/<int:pk>/ai/suggest/", views.ai_suggest, name="ai_suggest"),
    path("trips/<int:pk>/ai/batches/", views.ai_batches, name="ai_batches"),
    path("trips/<int:pk>/ai/batches/<int:batch_id>/", views.ai_batch_detail, name="ai_batch_detail"),
    path("trips/<int:pk>/ga-runs/", views.ga_runs, name="ga_runs"),
    path("trips/<int:pk>/ga-runs/<int:run_id>/", views.ga_run_detail, name="ga_run_detail"),
    path("trips/<int:pk>/ga-runs/<int:run_id>/replay/", views.ga_run_replay, name="ga_run_replay"),
    path("trips/<int:pk>/draft/", views.save_draft, name="save_draft"),
    path("trips/<int:pk>/preview/", views.create_preview, name="create_preview"),
    path("trips/<int:pk>/compare/<int:preview_id>/", views.compare, name="compare"),
    path("trips/<int:pk>/adopt/", views.adopt, name="adopt"),
    path("trips/<int:pk>/delete/", views.delete, name="delete"),
]
