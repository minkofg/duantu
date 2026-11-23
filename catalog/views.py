"""公共资料视图：展示当前可规划资料与仍待核实的来源记录。"""

from __future__ import annotations

from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Case, IntegerField, Q, Value, When
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from planning.shortcuts import handle_domain_errors, int_field

from . import reviews as catalog_reviews
from . import rules
from .media import CITY_PHOTO, PLACE_PHOTOS, place_photo
from .models import CatalogDataset, Place, PlaceVersion, ReviewStatus, Tag, TransportLeg
from .presentation import planning_catalogs
from .reservations import reservation_entry


def _latest_version(place: Place) -> PlaceVersion | None:
    return place.latest_version()


def _saved_codes(request):
    from planning.saved_places import saved_codes
    return saved_codes(request.user)


def place_list(request):
    saved_codes = _saved_codes(request)
    keyword = str(request.GET.get("q") or "").strip()
    tag_slug = str(request.GET.get("tag") or "").strip()
    filters = urlencode({key: value for key, value in (("q", keyword), ("tag", tag_slug)) if value})
    save_return_url = reverse("catalog:place_list")
    if filters:
        save_return_url = f"{save_return_url}?{filters}"

    places = (
        Place.objects.filter(kind="attraction", is_enabled=True, planning_allowed=True, is_synthetic=False)
        .select_related("dataset")
        .prefetch_related("tags")
    )
    if keyword:
        places = places.filter(
            Q(name__icontains=keyword)
            | Q(address__icontains=keyword)
            | Q(code__icontains=keyword)
            | Q(summary__icontains=keyword)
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
        Place.objects.filter(verification_status="pending_verification", is_synthetic=False)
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
            "image_credits": (CITY_PHOTO, *PLACE_PHOTOS.values()),
            "keyword": keyword,
            "save_return_url": save_return_url,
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
        "photo": place_photo(place.code),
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
    context.update(
        catalog_reviews.place_review_context(
            place=place,
            user=request.user,
            page_number=request.GET.get("page"),
            query_dict=request.GET,
        )
    )
    return render(request, "catalog/place_detail.html", context)


def _new_review_key() -> str:
    import uuid

    return uuid.uuid4().hex


def _place_reviews_redirect(place: Place, *, page: str | None = None):
    url = reverse("catalog:place_detail", args=[place.code])
    if page:
        try:
            page_num = int(str(page).strip())
        except (TypeError, ValueError):
            page_num = 1
        if page_num > 1:
            url = f"{url}?page={page_num}"
    return redirect(f"{url}#place-reviews")


@login_required
@handle_domain_errors
@require_POST
def add_review(request, code: str):
    place = get_object_or_404(Place, code=code)
    catalog_reviews.add_review(
        user=request.user,
        place=place,
        body=request.POST.get("body") or "",
        request_key=str(request.POST.get("request_key") or _new_review_key()),
    )
    messages.success(request, "景点评价已发表。")
    return _place_reviews_redirect(place)


@login_required
@handle_domain_errors
@require_POST
def edit_review(request, code: str, review_id: int):
    place = get_object_or_404(Place, code=code)
    review = catalog_reviews.own_review(request.user, place=place, review_id=review_id)
    result, _ = catalog_reviews.edit_review(
        user=request.user,
        review=review,
        body=request.POST.get("body") or "",
        expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
        request_key=str(request.POST.get("request_key") or _new_review_key()),
    )
    if result["status"] == ReviewStatus.HIDDEN:
        messages.warning(request, "评价已更新，但仍处于管理员隐藏状态，不会恢复公开。")
    else:
        messages.success(request, "评价已更新。")
    return _place_reviews_redirect(place, page=request.POST.get("page"))


@login_required
@handle_domain_errors
@require_POST
def delete_review(request, code: str, review_id: int):
    place = get_object_or_404(Place, code=code)
    review = catalog_reviews.own_review(request.user, place=place, review_id=review_id)
    expected_revision = int_field(request.POST, "expected_revision", "预期修订号", required=False)
    catalog_reviews.delete_review(
        user=request.user,
        review=review,
        request_key=str(request.POST.get("request_key") or _new_review_key()),
        expected_revision=expected_revision,
    )
    messages.success(request, "评价已删除。")
    return _place_reviews_redirect(place, page=request.POST.get("page"))


@require_GET
def place_suggest(request):
    """首页景点搜索框轻量联想接口，仅返回启用的真实可规划景点。"""

    keyword = str(request.GET.get("q") or "").strip()
    if not keyword:
        return JsonResponse({"items": []}, json_dumps_params={"ensure_ascii": False})

    places = (
        Place.objects.filter(
            kind="attraction",
            is_enabled=True,
            planning_allowed=True,
            is_synthetic=False,
        )
        .filter(
            Q(name__icontains=keyword)
            | Q(address__icontains=keyword)
            | Q(summary__icontains=keyword)
            | Q(code__icontains=keyword)
        )
        .annotate(
            match_rank=Case(
                When(name__istartswith=keyword, then=Value(0)),
                When(name__icontains=keyword, then=Value(1)),
                When(address__icontains=keyword, then=Value(2)),
                default=Value(3),
                output_field=IntegerField(),
            )
        )
        .order_by("match_rank", "code")[:8]
    )
    items = [
        {
            "code": place.code,
            "name": place.name,
            "address": place.address or "",
            "url": reverse("catalog:place_detail", args=[place.code]),
        }
        for place in places
    ]
    return JsonResponse({"items": items}, json_dumps_params={"ensure_ascii": False})
