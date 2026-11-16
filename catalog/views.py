"""公共资料视图：展示当前可规划资料与仍待核实的来源记录。"""

from __future__ import annotations

from django.db.models import Q
from django.shortcuts import get_object_or_404, render

from . import rules
from .models import CatalogDataset, Place, PlaceVersion, Tag, TransportLeg
from .presentation import planning_catalogs
from .reservations import reservation_entry


def _latest_version(place: Place) -> PlaceVersion | None:
    return place.latest_version()


def _saved_codes(request):
    from planning.saved_places import saved_codes
    return saved_codes(request.user)


def place_list(request):
    saved_codes = _saved_codes(request)
    source = "demo" if request.GET.get("source") == "demo" else "real"
    keyword = str(request.GET.get("q") or "").strip()
    tag_slug = str(request.GET.get("tag") or "").strip()

    places = (
        Place.objects.filter(kind="attraction", is_enabled=True, planning_allowed=True, is_synthetic=(source == "demo"))
        .select_related("dataset")
        .prefetch_related("tags")
    )
    if keyword:
        places = places.filter(
            Q(name__icontains=keyword) | Q(code__icontains=keyword) | Q(summary__icontains=keyword)
        )
    if tag_slug:
        places = places.filter(tags__slug=tag_slug)

    rows = []
    for place in places.order_by("dataset__is_synthetic", "dataset__title", "code"):
        version = _latest_version(place)
        metadata = (version.source_metadata or {}) if version is not None else {}
        raw_version = metadata.get("version") or {}
        provenance = metadata.get("provenance") or {}
        position = provenance.get("position") or {}
        rows.append({
            "place": place,
            "saved": place.code in saved_codes,
            "version": version,
            "ticket_scope": str(raw_version.get("ticket_type_scope") or ""),
            "duration_is_researcher": version is not None and version.duration_source_kind == "engineering_parameter",
            "position_note": "来源核对的参考点；入口未核实" if place.coordinate_status == "verified" else "",
            "duplicate_identity": provenance.get("duplicate_identity") or {},
        })

    # 待核实区域：只证明历史存在性，不可规划；不默认进入候选清单
    pending_places = (
        Place.objects.filter(verification_status="pending_verification")
        .select_related("dataset")
        .order_by("code")
    )
    pending_rows = []
    for place in pending_places:
        version = _latest_version(place)
        metadata = (version.source_metadata or {}) if version is not None else {}
        provenance = metadata.get("provenance") or {}
        duplicate = provenance.get("duplicate_identity") or {}
        duplicate_of = str(duplicate.get("duplicate_of") or "")
        duplicate_place = Place.objects.filter(code=duplicate_of).first() if duplicate_of else None
        pending_rows.append({
            "place": place,
            "version": version,
            "missing": rules.completeness_flags(version),
            "duplicate_of": duplicate_place,
            "position": provenance.get("position") or {},
        })
    return render(
        request,
        "catalog/place_list.html",
        {
            "rows": rows,
            "keyword": keyword, "source": source,
            "tag_slug": tag_slug,
            "tags": Tag.objects.filter(is_active=True),
            "pending_rows": pending_rows,
            "datasets": CatalogDataset.objects.order_by("-is_synthetic", "-checked_at", "title"),
            "planning_catalogs": planning_catalogs(),
        },
    )


def place_detail(request, code: str):
    place = get_object_or_404(Place, code=code)
    versions = list(place.versions.order_by("-version_no"))
    legs = list(
        TransportLeg.objects.filter(from_place=place)
        .select_related("to_place")
        .order_by("to_place__code", "-version_no")
    )
    latest_legs: dict[str, TransportLeg] = {}
    for leg in legs:
        latest_legs.setdefault(leg.to_place.code, leg)
    latest_version = versions[0] if versions else None
    closure_rules = rules.parse_closure_rules(getattr(latest_version, "closure_rules", None))
    closure_days = [rules.WEEKDAY_LABELS[day - 1] for day in closure_rules["weekday_closed"]]
    version_rows = []
    for version in versions:
        metadata = version.source_metadata or {}
        raw_version = metadata.get("version") or {}
        provenance = metadata.get("provenance") or {}
        classification = provenance.get("tag_classification") or {}
        position = provenance.get("position") or {}
        version_rows.append({
            "version": version,
            "ticket_scope": raw_version.get("ticket_type_scope", ""),
            "duration_note": raw_version.get("visit_duration_note", ""),
            "duration_source_kind": raw_version.get("duration_source_kind", version.duration_source_kind),
            "classification": classification,
            "position": position,
            "ticket_source_url": provenance.get("ticket_source_url", ""),
            "window_source_url": provenance.get("window_source_url", ""),
            "input_version": metadata.get("input_version", ""),
        })
    latest_metadata = (latest_version.source_metadata or {}) if latest_version is not None else {}
    latest_provenance = latest_metadata.get("provenance") or {}
    duplicate_identity = latest_provenance.get("duplicate_identity") or {}
    context = {
        "place": place,
        "is_saved": place.code in _saved_codes(request),
        "versions": versions,
        "version_rows": version_rows,
        "latest_version": latest_version,
        "reservation_entry": reservation_entry(place),
        "latest_position": latest_provenance.get("position") or {},
        "duplicate_identity": duplicate_identity,
        "latest_legs": sorted(latest_legs.values(), key=lambda item: item.to_place.code),
        "completeness": rules.completeness_flags(latest_version),
        "closure_rules": closure_rules,
        "closure_days": closure_days,
    }
    if place.is_enabled and place.planning_allowed:
        from maps import panels as map_panels
        context.update(map_panels.place_panel(place))
    return render(request, "catalog/place_detail.html", context)
