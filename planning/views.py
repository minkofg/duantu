"""规划视图：候选清单、行程、条件确认卡、草稿编排、预览、比较、采用、资料差异。

条件分两步：先看“待确认卡”（新值与旧值对照），再显式确认生成不可变条件版本。
表单出错时重新渲染同一页面并保留已填值。
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from django.contrib import messages
from django import forms
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.utils.http import url_has_allowed_host_and_scheme

from catalog.models import CatalogState, Place, Tag
from catalog.presentation import dataset_public_note, default_planning_catalog, planning_catalogs

from . import ai_services, request_log, search_services, services
from .calc_adapter import reservation_codes
from .errors import DomainError, InvalidInput, domain_error
from .models import CandidateEntry, PlanKind, Preview, Trip
from .shortcuts import (
    codes_field,
    handle_domain_errors,
    hhmm_field,
    int_field,
    render_domain_error,
)

REST_SLOT_MINIMUM = 4


def _new_request_key() -> str:
    return uuid.uuid4().hex


def _audit_missing_request_key(request, trip: Trip, *, action: str) -> str:
    """缺请求标识的生成尝试：分配服务器审计标识并记 input_error。

    这种请求**无法证明是同一次意图**，因此不可安全重放（每次都是新的审计标识），
    但它确实是一次生成尝试，必须留下输入错误记录，不能绕开统计；
    也不能把它说成「未登录/越权」——归属校验已经通过。
    """

    audit_key = f"audit-{uuid.uuid4().hex}"
    record, _created = request_log.start(
        owner=request.user,
        trip=trip,
        mode=search_services.mode_for(trip),
        source=request_log.SOURCE_MANUAL,
        request_key=audit_key,
        intent={"action": action, "audit": "missing_request_key"},
    )
    request_log.finish(
        record,
        outcome=request_log.OUTCOME_INPUT_ERROR,
        error_code="MISSING_REQUEST_KEY",
        message="缺少请求标识；本次请求未执行生成，也无法安全重放。",
        http_status=400,
    )
    return audit_key


def _terminal_replay_response(request, trip: Trip, replay: dict, *, kind: str):
    """重现已结束请求的原结论：不重新生成、不额外调用、不改写原结果。"""

    if replay["request_status"] == request_log.OUTCOME_INPUT_ERROR:
        # 原请求当初是输入错误，重投必须还是同样的状态码与原因
        return render_domain_error(
            request,
            domain_error(
                replay["error_code"] or "REQUEST_ALREADY_TERMINAL",
                replay["message"] or "该请求已结束（输入错误），返回原结果。",
                replay["http_status"],
            ),
        )
    messages.info(request, "该请求标识已结束，返回原结果；没有重新生成或重复调用。")
    if kind == "ai" and replay.get("batch_id"):
        return redirect("planning:ai_batch_detail", pk=trip.pk, batch_id=replay["batch_id"])
    if replay.get("run_id"):
        return redirect("planning:ga_run_detail", pk=trip.pk, run_id=replay["run_id"])
    return render_domain_error(
        request,
        domain_error(
            replay["error_code"] or "REQUEST_ALREADY_TERMINAL",
            replay["message"] or "该请求已结束，但没有可回查的运行记录。",
            409,
        ),
    )


def _yuan_to_cents(raw) -> int:
    text = str(raw or "").strip()
    if not text:
        raise InvalidInput("请填写单人门票预算。")
    try:
        amount = forms.DecimalField(min_value=0, max_digits=10, decimal_places=2).clean(text)
    except forms.ValidationError:
        raise InvalidInput("预算请填写 0 至 99999999.99 元，最多两位小数。") from None
    return int(amount * 100)


def _parse_date(raw: str):
    from .dates import planning_date
    return planning_date(raw)


def _rest_intervals_from_post(post) -> list[dict]:
    """按各段真实索引读取休息槽；空槽留空，段数不设上限。"""

    starts = post.getlist("rest_start")
    ends = post.getlist("rest_end")
    intervals: list[dict] = []
    for index, start in enumerate(starts):
        text = str(start).strip()
        if not text:
            continue
        end = ends[index] if index < len(ends) else ""
        if not str(end).strip():
            raise InvalidInput(f"第 {index + 1} 段休息缺少结束时刻。")
        intervals.append(
            {
                "start_sod": hhmm_field({"v": text}, "v", f"第 {index + 1} 段休息开始"),
                "end_sod": hhmm_field({"v": end}, "v", f"第 {index + 1} 段休息结束"),
                "label": "固定休息",
            }
        )
    return intervals


def _condition_payload(request, trip: Trip) -> dict:
    local_selection = request.POST.get("must_visit_form") == "1"
    origin_code = str(request.POST.get("origin_code") or "")
    origin = Place.objects.filter(code=origin_code, kind="origin").select_related("dataset").first()
    entries = list(
        CandidateEntry.objects.filter(owner=request.user)
        .select_related("place", "place__dataset")
    )
    if origin is None:
        scoped_entries = entries
    else:
        scoped_entries = [
            entry for entry in entries
            if entry.place.dataset_id == origin.dataset_id
            and entry.place.is_synthetic == origin.is_synthetic
            and entry.place.is_enabled
            and entry.place.planning_allowed
        ]
        blocked_must = [
            entry for entry in entries
            if not local_selection and entry.is_must_visit and entry not in scoped_entries
        ]
        if blocked_must:
            names = "、".join(entry.place.name for entry in blocked_must)
            raise InvalidInput(
                f"必去项“{names}”已停用或属于另一资料组；请先在候选清单取消必去，"
                "或新建行程选择与它相同的预设起点。"
            )
    return {
        "origin_code": origin_code,
        "depart_sod": hhmm_field(request.POST, "depart", "出发时刻"),
        "deadline_sod": hhmm_field(request.POST, "deadline", "返程截止"),
        "budget_cents": _yuan_to_cents(request.POST.get("budget_yuan")),
        "interest_tags": request.POST.getlist("interest_tags"),
        "rest_intervals": _rest_intervals_from_post(request.POST),
        "rest_node_codes": request.POST.getlist("rest_node_codes"),
        "candidate_codes": request.POST.getlist("candidate_codes") if local_selection else [entry.place.code for entry in scoped_entries],
        "must_visit_codes": request.POST.getlist("must_visit_codes") if local_selection else [entry.place.code for entry in scoped_entries if entry.is_must_visit],
        "reservation_codes": request.POST.getlist("reservation_codes"),
    }


def _order_from_post(post) -> list[str]:
    """顺序来自一组下拉框，用户看到的是景点名称，提交的是隐藏编码。"""

    values = [str(value) for value in post.getlist("order")]
    return [value for value in values if value]


# --------------------------------------------------------------------------- #
# 候选清单
# --------------------------------------------------------------------------- #


@login_required
@handle_domain_errors
def candidates(request):
    if request.method == "POST":
        action = request.POST.get("action")
        code = str(request.POST.get("place_code") or "")
        entry = CandidateEntry.objects.filter(owner=request.user, place__code=code).select_related("place", "place__dataset").first()
        if action == "add":
            place = Place.objects.filter(
                code=code, kind="attraction", is_enabled=True, planning_allowed=True
            ).first()
            if place is None:
                raise InvalidInput("该景点当前不可收藏，请选择其他景点。")
            CandidateEntry.objects.get_or_create(owner=request.user, place=place)
        elif action == "remove":
            CandidateEntry.objects.filter(owner=request.user, place__code=code).delete()
        elif action == "toggle_must":
            if entry is None:
                raise InvalidInput("该景点不在候选清单中。")
            if not entry.place.is_enabled or not entry.place.planning_allowed:
                raise InvalidInput("该景点当前停用或不可规划，不能设为必去；可从全局候选清单移除。")
            version = entry.place.latest_version()
            provenance = ((version.source_metadata or {}).get("provenance") or {}) if version else {}
            if (provenance.get("duplicate_identity") or {}).get("status") == "duplicate":
                raise InvalidInput("这是重复场馆审查记录，不能设为独立必去景点。")
            entry.is_must_visit = not entry.is_must_visit
            entry.save(update_fields=["is_must_visit"])
        else:
            raise InvalidInput("不支持的候选操作。")
        destination = request.POST.get("next", "")
        if destination and url_has_allowed_host_and_scheme(destination, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
            return redirect(destination)
        return redirect("planning:candidates")

    entries = list(
        CandidateEntry.objects.filter(owner=request.user)
        .select_related("place", "place__dataset")
        .prefetch_related("place__tags")
    )
    for entry in entries:
        version = entry.place.latest_version()
        provenance = ((version.source_metadata or {}).get("provenance") or {}) if version else {}
        entry.duplicate_identity = provenance.get("duplicate_identity") or {}
        entry.is_currently_plannable = bool(entry.place.is_enabled and entry.place.planning_allowed)
    chosen = {entry.place_id for entry in entries}
    available = [
        place
        for place in Place.objects.filter(kind="attraction", is_enabled=True, planning_allowed=True)
        .select_related("dataset")
        .prefetch_related("tags")
        if place.pk not in chosen
    ]
    source = "demo" if request.GET.get("source") == "demo" else "real"
    available = [place for place in available if place.is_synthetic == (source == "demo")]
    for place in available:
        place.version = place.latest_version()
    from .assistant_views import _state
    assistant_form_key = _state(request, None)["key"]
    return render(
        request,
        "planning/candidates.html",
        {
            "entries": entries,
            "available": available, "source": source,
            "assistant_form_key": assistant_form_key,
            "planning_catalogs": planning_catalogs(),
        },
    )


# --------------------------------------------------------------------------- #
# 行程
# --------------------------------------------------------------------------- #


@login_required
def trip_list(request):
    trips = Trip.objects.filter(owner=request.user, multiday__isnull=True)
    from catalog.media import CITY_PHOTO
    from .presentation import multiday_cover, trip_cover
    trips = list(trips.select_related('adopted_plan','current_condition'))
    for trip in trips:
        trip.stop_count = len(trip.adopted_plan.order) if trip.adopted_plan else 0
    multiday_plans = list(request.user.multiday_plans.prefetch_related('daily_trips').all())
    journeys = [{
        'uid': f'single-{trip.pk}', 'kind': 'single', 'object': trip,
        'start_date': trip.trip_date, 'end_date': None, 'days': 1,
        'status': trip.status, 'status_label': trip.get_status_display(),
        'can_delete': trip.status != 'in_progress', 'cover': trip_cover(trip),
        'stop_count': trip.stop_count, 'adopted': bool(trip.adopted_plan_id),
        'url': reverse('execution:detail' if trip.adopted_plan_id else 'planning:guided_result', args=[trip.pk]),
    } for trip in trips]
    for plan in multiday_plans:
        children = list(plan.daily_trips.all())
        active = any(day.status == 'in_progress' for day in children)
        if not plan.adopted_at:
            status, label = 'preview', '路线预览'
        elif children and all(day.status == 'finished' for day in children):
            status, label = 'finished', '已结束'
        elif active or any(day.status == 'finished' for day in children):
            status, label = 'in_progress', '进行中'
        else:
            status, label = 'not_started', '未开始'
        journeys.append({
            'uid': f'multiday-{plan.pk}', 'kind': 'multiday', 'object': plan,
            'start_date': plan.start_date, 'end_date': plan.end_date,
            'days': (plan.end_date - plan.start_date).days + 1,
            'status': status, 'status_label': label, 'can_delete': not active,
            'cover': multiday_cover(plan), 'adopted': bool(plan.adopted_at),
            'stop_count': len({code for day in plan.days for code in day.get('order', [])}),
            'url': reverse('planning:multiday_detail', args=[plan.pk]),
        })
    for entry in journeys:
        entry['cover_is_place'] = entry['cover'] is not CITY_PHOTO
    journeys.sort(key=lambda item: (item['object'].created_at, item['uid']), reverse=True)
    kind = request.GET.get('kind', 'all')
    if kind not in ('all', 'single', 'multiday'):
        kind = 'all'
    matching = [item for item in journeys if kind == 'all' or item['kind'] == kind]
    page = Paginator(matching, 12).get_page(request.GET.get('page', 1))
    query = request.GET.copy()
    query.pop('page', None)
    query['kind'] = kind
    return render(
        request,
        "planning/trip_list.html",
        {
            "trips": trips,
            "multiday_plans": multiday_plans,
            'journey_total': len(journeys), 'journey_filtered_total': len(matching),
            'journey_page': page, 'journey_kind': kind, 'journey_page_query': query.urlencode(),
            'journey_counts': {'single': len(trips), 'multiday': len(multiday_plans)},
            "default_planning_catalog": default_planning_catalog(),
        },
    )


@login_required
@handle_domain_errors
@require_POST
def trip_create(request):
    name = str(request.POST.get("name") or "").strip() or "未命名行程"
    trip_date = _parse_date(request.POST.get("trip_date"))
    trip = Trip.objects.create(owner=request.user, name=name, trip_date=trip_date)
    messages.success(request, "行程已创建，请先确认条件。")
    return redirect("planning:trip_detail", pk=trip.pk)


def _workflow_hint(trip: Trip, condition, adopted, previews) -> tuple[int, dict]:
    """只读展示：当前处于六步流程的第几步、下一步该做什么。

    纯展示用途——不改变任何业务语义，也不影响任何写入口。
    """

    if condition is None:
        return 3, {
            "title": "确认这次行程的条件",
            "desc": "起点、起返时刻、单人门票预算、兴趣与休息确认后，才会生成不可变的条件版本。",
            "anchor": "#conditions",
            "label": "去确认条件",
            "url_name": "",
        }
    if trip.status == "in_progress":
        return 6, {
            "title": "到执行页报告实际进度",
            "desc": "报告到达 / 游览开始 / 预计或实际离开 / 付款与休息；报错了可以纠错。",
            "anchor": "",
            "label": "打开执行页",
            "url_name": "execution:detail",
        }
    if adopted is not None:
        return 6, {
            "title": "计划已采用，可以开始执行",
            "desc": "开始前会再检查公共资料更新；开始后本次计划引用的资料被冻结。",
            "anchor": "#start",
            "label": "去开始执行",
            "url_name": "",
        }
    if any(item.is_valid for item in previews):
        return 5, {
            "title": "比较并采用一份预览",
            "desc": "看时间线、结束时刻与累计门票，确认没问题再点「确认采用该预览」。",
            "anchor": "#timeline",
            "label": "去比较并采用",
            "url_name": "",
        }
    return 4, {
        "title": "生成一份候选方案",
        "desc": "点「使用默认参数生成」即可；生成只是预览，不会自动采用。",
        "anchor": "#generate",
        "label": "去生成方案",
        "url_name": "",
    }


def _workbench_context(request, trip: Trip, post=None) -> dict:
    condition = trip.current_condition
    all_entries = list(
        CandidateEntry.objects.filter(owner=request.user)
        .select_related("place", "place__dataset")
        .prefetch_related("place__tags")
    )
    previews = list(trip.previews.order_by("-created_at")[:8])
    reservation_stale = False
    if condition is not None:
        _codes, reservation_stale = reservation_codes(condition, condition.trip_date or trip.trip_date)
    previous_condition = trip.conditions.order_by("-version_no")[1:2].first()

    draft = trip.plans.filter(kind=PlanKind.DRAFT).order_by("-version_no").first()
    draft_order = list(draft.order) if draft is not None else []
    # 复制来的行程还没有自己的草稿时，用参考顺序预填；资料组仍由起点决定。
    reference_order = [str(code) for code in (trip.reference_order or [])]
    base_order = draft_order if draft is not None else reference_order

    all_origins = [place for group in planning_catalogs() for place in group["origins"]]
    if condition is not None:
        selected_origin = condition.origin.code
        selected_dataset_id = condition.origin.dataset_id
        origins = [place for place in all_origins if place.dataset_id == selected_dataset_id]
    else:
        requested_origin = (
            str(post.get("origin_code") or "") if post is not None
            else str(request.GET.get("origin_code") or "")
        )
        valid_origins = {place.code for place in all_origins}
        if requested_origin in valid_origins:
            selected_origin = requested_origin
        else:
            default_catalog = default_planning_catalog()
            selected_origin = default_catalog["origins"][0].code if default_catalog else ""
        selected_place = next((place for place in all_origins if place.code == selected_origin), None)
        selected_dataset_id = selected_place.dataset_id if selected_place else None
        origins = all_origins

    same_group_entries = [
        entry for entry in all_entries
        if selected_dataset_id is None or entry.place.dataset_id == selected_dataset_id
    ]
    entries = [
        entry for entry in same_group_entries
        if entry.place.is_enabled and entry.place.planning_allowed
    ]
    other_dataset_candidate_count = len(all_entries) - len(entries)
    if condition:
        listed = {entry.place.code for entry in entries}
        entries.extend(SimpleNamespace(place=place) for place in Place.objects.filter(
            code__in=condition.candidate_codes, dataset_id=selected_dataset_id, is_enabled=True, planning_allowed=True
        ).exclude(code__in=listed))
    candidate_places = [entry.place for entry in entries]
    slot_count = max(len(candidate_places), len(base_order), 1)
    order_slots = base_order + [""] * (slot_count - len(base_order))
    selected_group = next(
        (group for group in planning_catalogs() if group["dataset"].pk == selected_dataset_id),
        None,
    )
    trip_catalog_note = (
        dataset_public_note(
            selected_group["dataset"],
            place_count=selected_group["attraction_count"],
        )
        if selected_group
        else "该行程尚未选择可规划的资料组。"
    )
    trip_catalog_note += "本行程只会纳入与预设起点同一资料组的启用候选；其它全局候选仍保留，但不会混入这组路段。"

    available_codes = {place.code for place in candidate_places}
    reference_missing = [code for code in reference_order if code not in available_codes]

    current_rests = [[int(item[0]), int(item[1])] for item in (condition.rest_intervals if condition else [])]
    rest_slot_count = max(REST_SLOT_MINIMUM, len(current_rests) + 1)
    rest_slots: list[list] = current_rests + [[None, None]] * (rest_slot_count - len(current_rests))

    if post is not None:
        # 出错重渲染时按各段真实索引回填用户刚提交的内容，空槽保持为空
        starts = post.getlist("rest_start")
        ends = post.getlist("rest_end")
        posted_rests: list[list] = []
        for index, start in enumerate(starts):
            posted_rests.append([start, ends[index] if index < len(ends) else ""])
        if posted_rests:
            rest_slots = posted_rests + [["", ""]] * max(0, REST_SLOT_MINIMUM - len(posted_rests))
        posted_order = [value for value in post.getlist("order")]
        if posted_order:
            order_slots = posted_order + [""] * max(0, slot_count - len(posted_order))

    if post is not None:
        selected_tags = post.getlist("interest_tags")
        selected_reservations = post.getlist("reservation_codes")
        selected_rest_node_codes = post.getlist("rest_node_codes")
    else:
        selected_tags = list(condition.interest_tags) if condition else []
        selected_reservations = list(condition.reserved_codes) if condition else []
        selected_rest_node_codes = list(condition.rest_node_codes or []) if condition else []

    origin_groups = [
        group for group in planning_catalogs()
        if condition is None or group["dataset"].pk == selected_dataset_id
    ]
    selected_origins = [
        place for place in origins
        if selected_dataset_id is None or place.dataset_id == selected_dataset_id
    ]
    rest_options = []
    for place in [*selected_origins, *candidate_places]:
        version = place.latest_version()
        status = getattr(version, "rest_allowed_status", "unknown") if version is not None else "unknown"
        allowed = getattr(version, "rest_allowed", False) if version is not None else False
        label = "资料明确允许" if status == "known" and allowed is True else ("资料明确不允许" if status == "known" else "许可未知")
        rest_options.append({"place": place, "status": status, "label": label})

    workflow_step, next_step = _workflow_hint(trip, condition, trip.adopted_plan, previews)
    # 展示用：把景点编码显示成名称（只读，不参与任何业务判断）
    place_names = services.place_name_map()
    return {
        "trip": trip,
        "condition": condition,
        "workflow_step": workflow_step,
        "next_step": next_step,
        "place_names": place_names,
        "selected_tags": selected_tags,
        "selected_candidate_codes": post.getlist("candidate_codes") if post is not None and post.get("must_visit_form") == "1" else (list(condition.candidate_codes) if condition else [entry.place.code for entry in entries]),
        "selected_must_codes": post.getlist("must_visit_codes") if post is not None and post.get("must_visit_form") == "1" else (list(condition.must_visit_codes) if condition else []),
        "selected_reservations": selected_reservations,
        "selected_rest_node_codes": selected_rest_node_codes,
        "rest_options": rest_options,
        "selected_origin": selected_origin,
        "previous_condition": previous_condition,
        "condition_diff": services.condition_diff(condition, previous_condition) if condition else [],
        "candidates": entries,
        "global_candidate_count": len(all_entries),
        "other_dataset_candidate_count": other_dataset_candidate_count,
        "candidate_places": candidate_places,
        "trip_catalog_note": trip_catalog_note,
        "trip_catalog": selected_group,
        "origin_groups": origin_groups,
        "origin_group_locked": condition is not None,
        "selected_dataset_id": selected_dataset_id,
        "order_slots": order_slots,
        "reference_order": reference_order,
        "reference_missing": reference_missing,
        "rest_slots": rest_slots,
        "draft": draft,
        "adopted": trip.adopted_plan,
        "plan_status": services.current_plan_status(trip),
        "catalog_diff": services.catalog_diff_for_plan(trip),
        "plans": list(trip.plans.order_by("-version_no")[:10]),
        "previews": previews,
        "latest_preview": previews[0] if previews else None,
        "origins": origins,
        "tags": list(Tag.objects.filter(is_active=True)),
        "reservation_stale": reservation_stale
        or bool(condition and condition.trip_date and condition.trip_date != trip.trip_date),
        "request_key": _new_request_key(),
        "catalog_revision": CatalogState.current(),
        "latest_result": (
            previews[0].result_snapshot
            if previews
            else (trip.adopted_plan.result_snapshot if trip.adopted_plan else {})
        ),
        "search_runs": list(trip.search_runs.all()[:5]),
        "ga_defaults": search_services.DEFAULT_PARAMS.as_dict(),
        "ga_mode": search_services.mode_for(trip),
        "ai": ai_services.ai_status(),
        "ai_patches": list(trip.condition_patches.filter(status="pending")[:5]),
        "ai_batches": list(trip.ai_batches.all()[:5]),
        "ai_request_key": _new_request_key(),
        "ai_last_reply": _last_ai_reply(trip),
        "form_values": post if post is not None else {},
        "form_error": None,
    }


@login_required
@handle_domain_errors
def trip_detail(request, pk: int):
    trip = services.get_own_trip(request.user, pk)
    context = _workbench_context(request, trip)
    # 地图面板：只在工作台页面装配，数据来自本人行程；加载必须由用户手动触发
    from maps import panels as map_panels

    context.update(map_panels.trip_panel(trip))
    return render(request, "planning/trip_detail.html", context)


@login_required
@handle_domain_errors
@require_POST
def review_conditions(request, pk: int):
    """条件待确认卡：先展示新值与旧值对照，再让本人显式确认。"""

    trip = services.get_own_trip(request.user, pk)
    try:
        payload = _condition_payload(request, trip)
        parsed = services.parse_condition_input(trip=trip, data=payload)
    except DomainError as exc:
        trip.refresh_from_db()
        context = _workbench_context(request, trip, request.POST)
        context["form_error"] = {"code": exc.code, "message": exc.message, "detail": exc.detail}
        return render(request, "planning/trip_detail.html", context, status=exc.http_status)

    context = _workbench_context(request, trip, request.POST)
    context.update(
        {
            "pending_rows": services.pending_condition_diff(trip=trip, parsed=parsed),
            "pending_payload": {
                "origin_code": payload["origin_code"],
                "depart": request.POST.get("depart"),
                "deadline": request.POST.get("deadline"),
                "budget_yuan": request.POST.get("budget_yuan"),
                "interest_tags": request.POST.getlist("interest_tags"),
                "reservation_codes": request.POST.getlist("reservation_codes"),
                "rest_node_codes": request.POST.getlist("rest_node_codes"),
                "rest_start": request.POST.getlist("rest_start"),
                "rest_end": request.POST.getlist("rest_end"),
                "must_visit_form": request.POST.get("must_visit_form", ""),
                "candidate_codes": payload["candidate_codes"],
                "must_visit_codes": payload["must_visit_codes"],
            },
        }
    )
    return render(request, "planning/condition_review.html", context)


@login_required
@handle_domain_errors
@require_POST
def confirm_conditions(request, pk: int):
    trip = services.get_own_trip(request.user, pk)
    try:
        services.confirm_conditions(
            user=request.user,
            trip=trip,
            expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
            data=_condition_payload(request, trip),
        )
    except DomainError as exc:
        trip.refresh_from_db()
        context = _workbench_context(request, trip, request.POST)
        context["form_error"] = {"code": exc.code, "message": exc.message, "detail": exc.detail}
        return render(request, "planning/trip_detail.html", context, status=exc.http_status)
    messages.success(request, "条件已确认并形成新的不可变条件版本。")
    return redirect("planning:trip_detail", pk=trip.pk)


@login_required
@handle_domain_errors
@require_POST
def update_basics(request, pk: int):
    trip = services.get_own_trip(request.user, pk)
    try:
        services.update_trip_basics(
            trip=trip,
            expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
            name=request.POST.get("name"),
            trip_date=_parse_date(request.POST.get("trip_date")),
        )
    except DomainError as exc:
        trip.refresh_from_db()
        context = _workbench_context(request, trip, request.POST)
        context["form_error"] = {"code": exc.code, "message": exc.message, "detail": exc.detail}
        return render(request, "planning/trip_detail.html", context, status=exc.http_status)
    messages.success(request, "行程名称与日期已更新；日期改变后请重新确认条件与预约。")
    return redirect("planning:trip_detail", pk=trip.pk)


@login_required
@handle_domain_errors
def catalog_diff(request, pk: int):
    """开始前资料差异页：逐字段列出已采用依据与当前资料的旧值/新值。"""

    trip = services.get_own_trip(request.user, pk)
    context = _workbench_context(request, trip)
    context["dependency_notes"] = services.dependency_notes(trip)
    return render(request, "planning/catalog_diff.html", context)


# --------------------------------------------------------------------------- #
# T4：系统内 DeepSeek 接入
# --------------------------------------------------------------------------- #


def _batch_explanation(batch, names: dict) -> dict:
    """按核算结构给出解释；模型理由不参与，缺数据保留未知。"""

    best = None
    for row in list(batch.candidates or []):
        verdict = row.get("verdict") if isinstance(row, dict) else None
        if verdict:
            best = verdict
            if verdict.get("formally_passed"):
                break
    if best is None:
        return ai_services.explain_result({}, names=names)
    conflicts = [
        {"code": code, "message": message, "node_id": None}
        for code, message in zip(
            best.get("conflict_codes", []) or [], best.get("conflict_messages", []) or []
        )
    ]
    payload = {
        "conflicts": conflicts,
        "fully_calculable": best.get("fully_calculable"),
        "formally_passed": best.get("formally_passed"),
        "budget_passed": None,
        "timeline_feasible": None,
    }
    return ai_services.explain_result(payload, names=names)


def _last_ai_reply(trip: Trip) -> str:
    """工作台展示最近一次澄清的模型回复；回复只是措辞，不代替确认。"""

    batch = trip.ai_batches.filter(kind="clarify").order_by("-id").first()
    if batch is None:
        return ""
    patch_row = trip.condition_patches.filter(batch=batch).order_by("-id").first()
    if patch_row is not None and patch_row.reply:
        return patch_row.reply
    if batch.response:
        return str(batch.response.get("message", "") or "")
    return ""


def _ai_context(request, trip: Trip) -> dict:
    return {
        "ai": ai_services.ai_status(),
        "ai_patches": list(trip.condition_patches.filter(status="pending")[:5]),
        "ai_batches": list(trip.ai_batches.all()[:8]),
        "ai_request_key": _new_request_key(),
        "ai_last_reply": _last_ai_reply(trip),
    }


@login_required
@handle_domain_errors
@require_POST
def ai_clarify(request, pk: int):
    """提交一句需求描述：生成待确认 patch 与问题，不写条件。"""

    trip = services.get_own_trip(request.user, pk)
    request_key = str(request.POST.get("request_key") or "")
    try:
        if not request_key:
            raise InvalidInput("缺少请求标识。")
        response, _replayed = ai_services.propose_condition_patch(
            user=request.user,
            trip=trip,
            expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
            user_text=request.POST.get("text") or "",
            request_key=request_key,
        )
    except DomainError as exc:
        trip.refresh_from_db()
        context = _workbench_context(request, trip)
        context.update(_ai_context(request, trip))
        context["form_error"] = {"code": exc.code, "message": exc.message, "detail": exc.detail}
        return render(request, "planning/trip_detail.html", context, status=exc.http_status)

    if not response["ok"]:
        messages.warning(request, f"AI 未给出可用变更：{response['message']}")
        return redirect("planning:trip_detail", pk=trip.pk)
    return redirect("planning:ai_patch_detail", pk=trip.pk, patch_id=response["patch_id"])


@login_required
@handle_domain_errors
def ai_patch_detail(request, pk: int, patch_id: int):
    """差异卡：旧值/新值/问题，用户在此显式确认。"""

    trip = services.get_own_trip(request.user, pk)
    patch = ai_services.own_patch(request.user, trip, patch_id)
    context = _workbench_context(request, trip)
    context.update(_ai_context(request, trip))
    context["patch"] = patch
    return render(request, "planning/ai_patch.html", context)


@login_required
@handle_domain_errors
@require_POST
def ai_patch_apply(request, pk: int, patch_id: int):
    trip = services.get_own_trip(request.user, pk)
    request_key = str(request.POST.get("request_key") or "")
    try:
        if not request_key:
            raise InvalidInput("缺少请求标识。")
        response, _replayed = ai_services.apply_condition_patch(
            user=request.user,
            trip=trip,
            patch_id=patch_id,
            expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
            request_key=request_key,
        )
    except DomainError as exc:
        trip.refresh_from_db()
        context = _workbench_context(request, trip)
        context.update(_ai_context(request, trip))
        context["form_error"] = {"code": exc.code, "message": exc.message, "detail": exc.detail}
        return render(request, "planning/trip_detail.html", context, status=exc.http_status)
    messages.success(request, f"已按确认生成新条件版本 v{response['condition_version_no']}。")
    return redirect("planning:trip_detail", pk=trip.pk)


@login_required
@handle_domain_errors
@require_POST
def ai_search(request, pk: int):
    """AI 辅助生成初始/剩余方案：一个 AI 批次 + 一个 GA 运行，不自动采用。"""

    trip = services.get_own_trip(request.user, pk)
    request_key = str(request.POST.get("request_key") or "").strip()
    if not request_key:
        _audit_missing_request_key(request, trip, action="ai-search")
        raise InvalidInput("缺少请求标识。")
    # 与纯 GA 同一套协议：预检前留痕、来源由入口固定、非法参数也留终态。
    record, created = request_log.start(
        owner=request.user,
        trip=trip,
        mode=search_services.mode_for(trip),
        source=request_log.SOURCE_MANUAL,
        request_key=request_key,
        intent=request_log.form_intent("ai-search", request.POST),
    )
    replay = request_log.terminal_replay(record)
    if replay is not None:
        return _terminal_replay_response(request, trip, replay, kind="ai")
    try:
        params, seed = search_services.parse_params(request.POST)
        response, replayed = ai_services.run_ai_assisted_search(
            user=request.user,
            trip=trip,
            expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
            params=params,
            seed=seed,
            request_key=request_key,
            source=request_log.SOURCE_MANUAL,
            record=record,
            owns_record=created,
        )
    except DomainError as exc:
        request_log.finish(
            record,
            outcome=request_log.outcome_for_exception(exc),
            error_code=exc.code,
            message=exc.message,
            http_status=exc.http_status,
            owned=created,
        )
        trip.refresh_from_db()
        context = _workbench_context(request, trip)
        context.update(_ai_context(request, trip))
        context["form_error"] = {"code": exc.code, "message": exc.message, "detail": exc.detail}
        return render(request, "planning/trip_detail.html", context, status=exc.http_status)

    if replayed:
        messages.info(request, "该请求已处理过，返回原批次结果，没有重复调用或重复搜索。")
    elif response["ok"]:
        messages.success(
            request,
            f"AI 批次 #{response['batch_id']} 完成：模型尝试 {response['attempts']} 次、"
            f"候选核算 {response['calculations']} 次、来源 {response['source']}。",
        )
    else:
        messages.warning(request, "AI 未产出可用方案；批次已留痕，可查看原因或改用纯 GA。")
    return redirect("planning:ai_batch_detail", pk=trip.pk, batch_id=response["batch_id"])


@login_required
@handle_domain_errors
@require_POST
def ai_suggest(request, pk: int):
    """独立建议：最多 1 次调用、至多 3 条候选核算，不启动 GA。"""

    trip = services.get_own_trip(request.user, pk)
    request_key = str(request.POST.get("request_key") or "")
    try:
        if not request_key:
            raise InvalidInput("缺少请求标识。")
        response, _replayed = ai_services.run_standalone_suggestion(
            user=request.user,
            trip=trip,
            expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
            user_text=request.POST.get("text") or "",
            request_key=request_key,
        )
    except DomainError as exc:
        trip.refresh_from_db()
        context = _workbench_context(request, trip)
        context.update(_ai_context(request, trip))
        context["form_error"] = {"code": exc.code, "message": exc.message, "detail": exc.detail}
        return render(request, "planning/trip_detail.html", context, status=exc.http_status)
    if not response["ok"]:
        messages.warning(request, f"独立建议未产出可用候选：{response['message']}")
    return redirect("planning:ai_batch_detail", pk=trip.pk, batch_id=response["batch_id"])


@login_required
@handle_domain_errors
def ai_batches(request, pk: int):
    trip = services.get_own_trip(request.user, pk)
    context = _workbench_context(request, trip)
    context.update(_ai_context(request, trip))
    context["batches"] = list(trip.ai_batches.all()[:50])
    return render(request, "planning/ai_batches.html", context)


@login_required
@handle_domain_errors
def ai_batch_detail(request, pk: int, batch_id: int):
    trip = services.get_own_trip(request.user, pk)
    batch = ai_services.own_batch(request.user, trip, batch_id)
    names = {place.code: place.name for place in Place.objects.all()}
    context = _workbench_context(request, trip)
    context.update(_ai_context(request, trip))
    context.update(
        {
            "batch": batch,
            "calls": list(batch.calls.all()),
            "candidate_rows": list(batch.candidates or []),
            "derived_rows": list(batch.derived_seeds or []),
            "route_names": names,
            "explanation": _batch_explanation(batch, names),
        }
    )
    return render(request, "planning/ai_batch_detail.html", context)


# --------------------------------------------------------------------------- #
# 遗传算法（纯 GA 生成初始方案 / 预览剩余方案）
# --------------------------------------------------------------------------- #


@login_required
@handle_domain_errors
@require_POST
def ga_search(request, pk: int):
    """跑一次纯 GA 搜索；结果只生成预览，不自动采用。"""

    trip = services.get_own_trip(request.user, pk)
    request_key = str(request.POST.get("request_key") or "").strip()
    if not request_key:
        _audit_missing_request_key(request, trip, action="ga-search")
        raise InvalidInput("缺少请求标识，无法安全地重复提交。")
    # 请求级留痕发生在**参数预检之前**：非法参数（例如 population=abc）同样留下终态，
    # 同一请求标识重投同一份表单只算一次；换了内容则由 request_log 拒绝并审计。
    # 归属校验（get_own_trip）在这之前，越权/未登录不会记到他人名下。
    # 来源由 HTTP 入口固定为日常使用：开发/固定实验只能走受控服务入口。
    record, created = request_log.start(
        owner=request.user,
        trip=trip,
        mode=search_services.mode_for(trip),
        source=request_log.SOURCE_MANUAL,
        request_key=request_key,
        intent=request_log.form_intent("ga-search", request.POST),
    )
    replay = request_log.terminal_replay(record)
    if replay is not None:
        return _terminal_replay_response(request, trip, replay, kind="ga")
    try:
        params, seed = search_services.parse_params(request.POST)
        response, replayed = search_services.run_genetic_search(
            user=request.user,
            trip=trip,
            expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
            params=params,
            seed=seed,
            request_key=request_key,
            source=request_log.SOURCE_MANUAL,
            record=record,
            owns_record=created,
        )
    except DomainError as exc:
        request_log.finish(
            record,
            outcome=request_log.outcome_for_exception(exc),
            error_code=exc.code,
            message=exc.message,
            http_status=exc.http_status,
            owned=created,
        )
        trip.refresh_from_db()
        context = _workbench_context(request, trip)
        context["form_error"] = {"code": exc.code, "message": exc.message, "detail": exc.detail}
        return render(request, "planning/trip_detail.html", context, status=exc.http_status)

    if replayed:
        messages.info(request, "该请求已处理过，返回原运行结果，没有重新搜索。")
    elif response["ok"]:
        messages.success(
            request,
            f"纯 GA 运行 #{response['run_id']} 完成：停止原因 {response['stop_reason']}，"
            f"评价提交 {response['counts']['submissions']} 次（命中 {response['counts']['cache_hits']} 次）。",
        )
    else:
        messages.warning(request, response.get("message") or "本次运行未采用。")
    return redirect("planning:ga_run_detail", pk=trip.pk, run_id=response["run_id"])


@login_required
@handle_domain_errors
def ga_runs(request, pk: int):
    """本人可见的运行列表。"""

    trip = services.get_own_trip(request.user, pk)
    context = _workbench_context(request, trip)
    context["runs"] = list(trip.search_runs.all()[:50])
    return render(request, "planning/search_runs.html", context)


@login_required
@handle_domain_errors
def ga_run_detail(request, pk: int, run_id: int):
    """运行详情与逐代摘要，仅本人可见。"""

    trip = services.get_own_trip(request.user, pk)
    run = search_services.own_search_run(request.user, trip, run_id)
    context = _workbench_context(request, trip)
    context.update(_run_context(run, trip))
    return render(request, "planning/search_run_detail.html", context)


def _run_context(run, trip: Trip) -> dict:
    """运行详情/列表共用的展示上下文：景点名称、停止原因中文、重放结论。"""

    names = {place.code: place.name for place in Place.objects.all()}
    return {
        "run": run,
        "rows": search_services.run_detail_rows(run),
        "best_route_label": search_services.route_label(run.best_order, names),
        # 主视图只显示景点名（编码在技术详情里）；未知编码原样回显，不编造
        "best_route_names": " → ".join(names.get(code, code) for code in (run.best_order or [])),
        "replay": None,
        "replay_error": "",
    }


@login_required
@handle_domain_errors
@require_POST
def ga_run_replay(request, pk: int, run_id: int):
    """按持久化的完整输入重放一次，页面展示可核查的对比。"""

    trip = services.get_own_trip(request.user, pk)
    run = search_services.own_search_run(request.user, trip, run_id)
    context = _workbench_context(request, trip)
    context.update(_run_context(run, trip))
    try:
        context["replay"] = search_services.replay_search_run(run=run)
    except DomainError as exc:
        context["replay_error"] = exc.message
    return render(request, "planning/search_run_detail.html", context)


@login_required
@handle_domain_errors
@require_POST
def save_draft(request, pk: int):
    trip = services.get_own_trip(request.user, pk)
    order = _order_from_post(request.POST)
    try:
        services.save_draft_order(
            trip=trip,
            expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
            order=order,
        )
    except DomainError as exc:
        trip.refresh_from_db()
        context = _workbench_context(request, trip, request.POST)
        context["form_error"] = {"code": exc.code, "message": exc.message, "detail": exc.detail}
        return render(request, "planning/trip_detail.html", context, status=exc.http_status)
    messages.success(request, "草稿顺序已保存。")
    return redirect("planning:trip_detail", pk=trip.pk)


@login_required
@handle_domain_errors
@require_POST
def create_preview(request, pk: int):
    trip = services.get_own_trip(request.user, pk)
    order = _order_from_post(request.POST)
    if not order:
        draft = trip.plans.filter(kind=PlanKind.DRAFT).order_by("-version_no").first()
        order = list(draft.order) if draft is not None else []
    try:
        preview = services.create_preview(
            trip=trip,
            expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
            order=order,
        )
    except DomainError as exc:
        trip.refresh_from_db()
        context = _workbench_context(request, trip, request.POST)
        context["form_error"] = {"code": exc.code, "message": exc.message, "detail": exc.detail}
        return render(request, "planning/trip_detail.html", context, status=exc.http_status)
    messages.success(request, "已生成核算预览；预览不会覆盖当前采用的计划。")
    return redirect("planning:compare", pk=trip.pk, preview_id=preview.pk)


@login_required
@handle_domain_errors
def compare(request, pk: int, preview_id: int):
    trip = services.get_own_trip(request.user, pk)
    preview = services.get_own_preview(request.user, trip, preview_id)
    context = _workbench_context(request, trip)
    diff = services.compare_preview(trip, preview)
    # 展示用：差异里的编码换成景点名（只读，不参与任何业务判断）
    names = context["place_names"]
    context.update(
        {
            "preview": preview,
            "diff": diff,
            "before_names": [names.get(code, code) for code in (diff.get("before_order") or [])],
            "after_names": [names.get(code, code) for code in (diff.get("after_order") or [])],
            "added_names": [names.get(code, code) for code in (diff.get("added") or [])],
            "removed_names": [names.get(code, code) for code in (diff.get("removed") or [])],
        }
    )
    return render(request, "planning/compare.html", context)


@login_required
@handle_domain_errors
@require_POST
def adopt(request, pk: int):
    trip = services.get_own_trip(request.user, pk)
    preview_id = int_field(request.POST, "preview_id", "预览编号")
    expected_revision = int_field(request.POST, "expected_revision", "预期修订号")
    request_key = str(request.POST.get("request_key") or "")
    if not request_key:
        raise InvalidInput("缺少请求标识，无法安全地重复提交。")
    response, replayed = services.adopt_preview(
        user=request.user,
        trip=trip,
        preview_id=preview_id,
        expected_revision=expected_revision,
        request_key=request_key,
    )
    if replayed:
        messages.info(request, "该请求已处理过，返回原采用结果。")
    else:
        messages.success(request, f"已采用计划 v{response['plan_version_no']}。")
    return redirect("planning:trip_detail", pk=trip.pk)


@login_required
@handle_domain_errors
@require_POST
def delete(request, pk: int):
    trip = services.get_own_trip(request.user, pk)
    services.delete_trip(
        trip=trip, expected_revision=int_field(request.POST, "expected_revision", "预期修订号")
    )
    messages.success(request, "行程已删除。")
    return redirect("planning:trip_list")


__all__ = [
    "candidates",
    "trip_list",
    "trip_create",
    "trip_detail",
    "review_conditions",
    "confirm_conditions",
    "update_basics",
    "catalog_diff",
    "save_draft",
    "create_preview",
    "compare",
    "adopt",
    "delete",
    "Preview",
    "codes_field",
]
