"""Presentation helpers for the currently enabled public planning catalogs."""
from __future__ import annotations

from datetime import date

from .models import CatalogDataset, Place


def planning_catalogs() -> list[dict]:
    """Return active datasets grouped by source; catalog membership is never mixed here."""

    dataset_ids = (
        Place.objects.filter(
            dataset__isnull=False,
            is_enabled=True,
            planning_allowed=True,
        )
        .values_list("dataset_id", flat=True)
        .distinct()
    )
    groups = []
    for dataset in CatalogDataset.objects.filter(pk__in=dataset_ids):
        places = list(
            Place.objects.filter(
                dataset=dataset,
                is_enabled=True,
                planning_allowed=True,
                is_synthetic=dataset.is_synthetic,
            )
            .select_related("dataset")
            .prefetch_related("tags")
            .order_by("code")
        )
        attractions = [place for place in places if place.kind == "attraction"]
        origins = [place for place in places if place.kind == "origin"]
        if not attractions or not origins:
            continue
        groups.append(
            {
                "dataset": dataset,
                "title": dataset.title,
                "source_date": dataset.source_date,
                "checked_at": dataset.checked_at,
                "source_url": dataset.source_url,
                "is_synthetic": dataset.is_synthetic,
                "attractions": attractions,
                "origins": origins,
                "attraction_count": len(attractions),
            }
        )

    def sort_key(group: dict) -> tuple:
        dataset = group["dataset"]
        date_value = dataset.checked_at or dataset.source_date or date.min
        return (
            bool(dataset.is_synthetic),
            -date_value.toordinal(),
            -group["attraction_count"],
            dataset.key,
        )

    return sorted(groups, key=sort_key)


def active_real_catalog() -> dict | None:
    return next((group for group in planning_catalogs() if not group["is_synthetic"]), None)


def default_planning_catalog() -> dict | None:
    groups = planning_catalogs()
    return next((group for group in groups if not group["is_synthetic"]), groups[0] if groups else None)


def public_catalog_context(_request) -> dict:
    groups = planning_catalogs()
    active_real = next((group for group in groups if not group["is_synthetic"]), None)
    default = active_real or (groups[0] if groups else None)
    return {
        "planning_catalogs": groups,
        "active_real_catalog": active_real,
        "default_planning_catalog": default,
        "active_real_catalog_note": (
            dataset_public_note(
                active_real["dataset"],
                place_count=active_real["attraction_count"],
            )
            if active_real
            else ""
        ),
    }


def dataset_public_note(dataset: CatalogDataset | None, *, place_count: int | None = None) -> str:
    """Short customer-facing source/traffic summary; omit internal keys and diagnostics."""

    if dataset is None:
        return "当前没有可用于规划的完整景点与起点资料。"
    if dataset.is_synthetic:
        return "这是独立的合成演示资料，不代表真实景点或真实道路时间。"
    checked = dataset.checked_at or dataset.source_date
    count_note = f"目前有 {place_count} 个已启用真实景点。" if place_count is not None else ""
    checked_note = f"来源于 {dataset.title}，核验日期 {checked}。" if checked else f"来源于 {dataset.title}。"
    return (
        checked_note + count_note +
        "位置为来源核对的参考点；交通时间来自本地静态 OSRM/OpenStreetMap 路段，不含实时交通，"
        "也不证明停车或下客入口。"
    )


def dataset_group_for_place(groups: list[dict], place: Place | None) -> dict | None:
    if place is None or place.dataset_id is None:
        return None
    return next((group for group in groups if group["dataset"].pk == place.dataset_id), None)
