"""T5 分享视图：公开列表/详情、本人发布管理与评论、独立复制。

- 公开页面只读投影，不借私有 FK 取数；
- 所有写操作 POST + CSRF，走服务层的 CAS/幂等；
- 归属校验失败统一 404，不泄露他人对象是否存在。
"""

from __future__ import annotations

from urllib.parse import urlsplit

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import Resolver404, resolve, reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from planning import services as planning_services
from planning.errors import DomainError, InvalidInput
from planning.models import CandidateEntry, Trip
from planning.shortcuts import handle_domain_errors, int_field

from catalog.models import Place

from . import services
from .models import PublicRoute, PublicStatus


def _new_key() -> str:
    import uuid

    return uuid.uuid4().hex


def _public_context(request, *, extra: dict | None = None) -> dict:
    context = {
        "request_key": _new_key(),
        "origin_kind_labels": {"synthetic": "合成数据", "real": "真实资料"},
    }
    context.update(extra or {})
    return context


def _public_detail_comments_url(route_id: int, *, page: str | None = None) -> str:
    url = reverse("sharing:public_detail", args=[route_id])
    if page:
        try:
            page_num = int(str(page).strip())
        except (TypeError, ValueError):
            page_num = 1
        if page_num > 1:
            url = f"{url}?page={page_num}"
    return f"{url}#public-route-comments"


def _comment_redirect(request, *, comment):
    next_url = str(request.POST.get("next") or "").strip()
    if next_url:
        if url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            parsed = urlsplit(next_url)
            if not parsed.scheme and not parsed.netloc and parsed.path.startswith("/"):
                try:
                    match = resolve(parsed.path)
                except Resolver404:
                    match = None
                if match is not None and match.view_name == "sharing:public_detail":
                    if int(match.kwargs.get("route_id", -1)) == comment.public_route_id:
                        target = parsed.path
                        if parsed.query:
                            target = f"{target}?{parsed.query}"
                        fragment = parsed.fragment or "public-route-comments"
                        return redirect(f"{target}#{fragment}")
                if match is not None and match.view_name == "sharing:my_comments":
                    target = parsed.path
                    if parsed.query:
                        target = f"{target}?{parsed.query}"
                    return redirect(target)
        return redirect("sharing:my_comments")

    if str(request.POST.get("source") or "").strip() == "public_detail":
        return redirect(_public_detail_comments_url(comment.public_route_id, page=request.POST.get("page")))

    return redirect("sharing:my_comments")


# --------------------------------------------------------------------------- #
# 公开页面
# --------------------------------------------------------------------------- #


@handle_domain_errors
def public_list(request):
    """公开路线列表；只展示可见公开副本的允许字段。"""

    visible = services.visible_routes().select_related("latest_version")
    samples = _route_cards(visible.filter(sample_key__isnull=False).order_by("pk"))
    community = _route_cards(visible.filter(sample_key__isnull=True)[:60])
    groups = [{"title": "大家的分享", "routes": community}]
    if samples:
        groups.insert(0, {"title": "系统示例", "routes": samples, "is_sample": True})
    return render(request, "sharing/public_list.html", _public_context(request, extra={"route_groups": groups}))


def _route_cards(queryset):
    routes = []
    for route in queryset:
        version = route.latest_version
        projection = version.projection if version is not None else {}
        stops = projection.get("stops") or []
        routes.append(
            {
                "id": route.pk,
                "title": projection.get("title") or route.title,
                "summary": projection.get("summary") or route.summary,
                "author_nickname": projection.get("author_nickname") or route.author_nickname,
                "stop_count": len(stops),
                "stop_names": [stop["name"] for stop in stops if stop.get("name")],
                "standard_ticket_cents": projection.get("standard_ticket_cents"),
                "depart": projection.get("depart", ""),
                "deadline": projection.get("deadline", ""),
            }
        )
    return routes


@handle_domain_errors
def public_detail(request, route_id: int):
    route = services.get_visible_route(route_id)
    version = route.latest_version
    projection = version.projection if version is not None else {}
    from maps import panels as map_panels

    context = _public_context(
        request,
        extra={
            "route": route,
            "projection": projection,
            "version": version,
            "map_notice": "地图为在线显示：需手动点击加载，关闭或断网时不会显示成功状态。",
        },
    )
    context.update(
        services.public_route_comment_context(
            route=route,
            user=request.user,
            page_number=request.GET.get("page"),
            query_dict=request.GET,
        )
    )
    # 公开页只读公开投影（坐标与核实状态本身是公共资料，不是私人数据）
    context.update(map_panels.public_panel(route, projection))
    from maps.public_preview import build_public_preview

    context["public_map_preview"] = build_public_preview(
        context["map_panel"]["payload"], include_atlas=True
    )
    return render(request, "sharing/public_detail.html", context)


@login_required
@handle_domain_errors
@require_POST
def copy_route(request, route_id: int):
    route = PublicRoute.objects.filter(pk=route_id).first()
    if route is None:
        from planning.errors import NotFoundOrForbidden

        raise NotFoundOrForbidden("公开路线不存在。")
    result, _ = services.copy_public_route(
        user=request.user, route=route, request_key=str(request.POST.get("request_key") or _new_key())
    )
    return redirect("planning:guided_edit", pk=result["trip_id"])


@login_required
@handle_domain_errors
def copy_result(request, trip_id: int):
    """复制落地页：让新用户看到参考顺序、缺失项与下一步，而不是只拿到一个空壳。

    展示的是**当前**资料状态（不是复制那一刻的缓存），所以之后有景点被停用也能看到。
    """

    trip = planning_services.get_own_trip(request.user, trip_id)
    codes = [str(code) for code in (trip.reference_order or [])]
    places = {place.code: place for place in Place.objects.filter(code__in=codes)} if codes else {}
    chosen = set(
        CandidateEntry.objects.filter(owner=request.user, place__code__in=codes).values_list("place__code", flat=True)
    )
    rows = [
        {
            "code": code,
            "name": places[code].name if code in places else code,
            "available": bool(code in places and places[code].is_enabled),
            "is_candidate": code in chosen,
        }
        for code in codes
    ]
    missing = [row["code"] for row in rows if not row["available"]]
    return render(
        request,
        "sharing/copy_result.html",
        _public_context(
            request,
            extra={
                "trip": trip,
                "rows": rows,
                "missing_or_disabled": missing,
                "has_draft": trip.plans.exists(),
            },
        ),
    )


@login_required
@handle_domain_errors
@require_POST
def add_comment(request, route_id: int):
    route = PublicRoute.objects.filter(pk=route_id).first()
    if route is None:
        from planning.errors import NotFoundOrForbidden

        raise NotFoundOrForbidden("公开路线不存在。")
    services.add_comment(
        user=request.user,
        route=route,
        body=request.POST.get("body") or "",
        request_key=str(request.POST.get("request_key") or _new_key()),
    )
    messages.success(request, "评论已发表。")
    return redirect(_public_detail_comments_url(route.pk))


# --------------------------------------------------------------------------- #
# 本人发布管理
# --------------------------------------------------------------------------- #


@login_required
@handle_domain_errors
def my_routes(request):
    routes = PublicRoute.objects.filter(owner=request.user).select_related("latest_version")
    rows = []
    for route in routes[:60]:
        version = route.latest_version
        rows.append(
            {
                "id": route.pk,
                "title": route.title,
                "status": route.get_status_display(),
                "status_code": route.status,
                "revision": route.revision,
                "version_no": version.version_no if version is not None else None,
                "stop_count": len((version.projection or {}).get("stops") or []) if version else 0,
                "updated_at": route.updated_at,
            }
        )
    return render(request, "sharing/my_routes.html", _public_context(request, extra={"routes": rows}))


@login_required
@handle_domain_errors
def manage_route(request, route_id: int):
    route = services.own_public_route(request.user, route_id)
    versions = route.versions.order_by("-version_no")
    public_url = request.build_absolute_uri(reverse("sharing:public_detail", args=[route.pk])) if route.is_visible else ""
    return render(
        request,
        "sharing/manage_route.html",
        _public_context(
            request,
            extra={
                "route": route,
                "public_url": public_url,
                "local_only_link": urlsplit(public_url).hostname in {"127.0.0.1", "localhost", "::1"},
                "versions": versions,
                "comments": route.comments.order_by("-created_at"),
                "trips": Trip.objects.filter(owner=request.user).order_by("-created_at")[:20],
            },
        ),
    )


@login_required
@handle_domain_errors
def publish_preview(request, pk: int):
    """发布前预览：展示将公开的字段清单与复核结论，由本人确认后才提交。

    预览与提交用**同一组确认项**（`PUBLISH_CONFIRMATIONS`），服务端会再校验一次。
    有阻断项时不构造投影，直接展示阻断原因。
    """

    from .projection import build_projection

    trip = planning_services.get_own_trip(request.user, pk)
    plan_id = request.GET.get("plan_id")
    plan = services.publishable_plan(trip, plan_id=int(plan_id) if plan_id else None)
    reviewed, blockers = services.review_for_publish(trip, plan)
    projection = None
    if not blockers:
        projection = build_projection(
            title=trip.name,
            summary="",
            author_nickname=services._public_nickname(request.user),
            origin_kind=services.dataset_metadata_for_origin(plan.condition_version.origin)[0],
            dataset_note=services.dataset_metadata_for_origin(plan.condition_version.origin)[1],
            order=list(plan.order),
            origin_code=plan.condition_version.origin.code,
            depart_sod=plan.condition_version.depart_sod,
            deadline_sod=plan.condition_version.deadline_sod,
            used_versions=reviewed["used_versions"],
            catalog_revision=reviewed["catalog_revision"],
        )
    return render(
        request,
        "sharing/publish_preview.html",
        _public_context(
            request,
            extra={
                "trip": trip,
                "plan": plan,
                "projection": projection,
                "blockers": blockers,
                "basis": reviewed["basis"],
                "result": reviewed["result"],
                "confirmations": [
                    {"code": code, "label": services.CONFIRMATION_LABELS[code]}
                    for code in services.PUBLISH_CONFIRMATIONS
                ],
            },
        ),
    )


@login_required
@handle_domain_errors
@require_POST
def publish(request, pk: int):
    """发布：先展示将公开的字段，由本人确认后提交。"""

    trip = planning_services.get_own_trip(request.user, pk)
    plan_id = request.POST.get("plan_id")
    confirmed = [item for item in request.POST.getlist("confirmed_field") if item]
    result, replayed = services.publish_route(
        user=request.user,
        trip=trip,
        expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
        request_key=str(request.POST.get("request_key") or _new_key()),
        title=request.POST.get("title") or trip.name,
        summary=request.POST.get("summary") or "",
        plan_id=int(plan_id) if plan_id else None,
        confirmed_fields=confirmed,
    )
    messages.success(request, f"已发布公开路线（版本 v{result['version_no']}）。")
    return redirect("sharing:manage_route", route_id=result["route_id"])


@login_required
@handle_domain_errors
@require_POST
def save_full_draft(request, pk: int):
    trip = planning_services.get_own_trip(request.user, pk)
    confirmed = [item for item in request.POST.getlist("confirmed_field") if item]
    result, _ = services.save_remaining_as_draft(
        user=request.user,
        trip=trip,
        expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
        request_key=str(request.POST.get("request_key") or _new_key()),
        confirmed_fields=confirmed,
    )
    messages.success(request, result["note"])
    return redirect("planning:trip_detail", pk=result["trip_id"])


@login_required
@handle_domain_errors
@require_POST
def update_route(request, route_id: int):
    route = services.own_public_route(request.user, route_id)
    plan_id = request.POST.get("plan_id")
    confirmed = [item for item in request.POST.getlist("confirmed_field") if item]
    result, _ = services.update_public_route(
        user=request.user,
        route=route,
        expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
        request_key=str(request.POST.get("request_key") or _new_key()),
        title=request.POST.get("title"),
        summary=request.POST.get("summary"),
        plan_id=int(plan_id) if plan_id else None,
        confirmed_fields=confirmed,
    )
    messages.success(request, f"公开副本已更新（新公开版本 v{result['version_no']}）。")
    return redirect("sharing:manage_route", route_id=result["route_id"])


@login_required
@handle_domain_errors
@require_POST
def withdraw(request, route_id: int):
    route = services.own_public_route(request.user, route_id)
    services.withdraw_route(
        user=request.user,
        route=route,
        expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
        request_key=str(request.POST.get("request_key") or _new_key()),
    )
    messages.success(request, "已撤回公开路线；他人已复制的草稿不受影响。")
    return redirect("sharing:my_routes")


@login_required
@handle_domain_errors
@require_POST
def delete_public(request, route_id: int):
    route = services.own_public_route(request.user, route_id)
    services.delete_route(
        user=request.user,
        route=route,
        expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
        request_key=str(request.POST.get("request_key") or _new_key()),
    )
    messages.success(request, "已删除公开副本；他人已复制的草稿不受影响。")
    return redirect("sharing:my_routes")


# --------------------------------------------------------------------------- #
# 本人评论
# --------------------------------------------------------------------------- #


@login_required
@handle_domain_errors
def my_comments(request):
    from .models import PublicRouteComment

    rows = PublicRouteComment.objects.filter(author=request.user).select_related("public_route")[:80]
    return render(request, "sharing/my_comments.html", _public_context(request, extra={"comments": rows}))


@login_required
@handle_domain_errors
@require_POST
def edit_comment(request, comment_id: int):
    comment = services.own_comment(request.user, comment_id)
    result, _ = services.edit_comment(
        user=request.user,
        comment=comment,
        body=request.POST.get("body") or "",
        expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
        request_key=str(request.POST.get("request_key") or _new_key()),
    )
    if result["status"] == "hidden":
        messages.warning(request, "评论已更新，但仍处于管理员隐藏状态，不会恢复公开。")
    else:
        messages.success(request, "评论已更新。")
    return _comment_redirect(request, comment=comment)


@login_required
@handle_domain_errors
@require_POST
def delete_comment(request, comment_id: int):
    comment = services.own_comment(request.user, comment_id)
    expected_revision = int_field(request.POST, "expected_revision", "预期修订号", required=False)
    services.delete_comment(
        user=request.user,
        comment=comment,
        request_key=str(request.POST.get("request_key") or _new_key()),
        expected_revision=expected_revision,
    )
    messages.success(request, "评论已删除。")
    return _comment_redirect(request, comment=comment)
