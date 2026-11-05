"""执行视图：开始、分步报告、纠错、剩余核算展示、结束、幂等结果查询。

表单出错时重新渲染同一页面并保留已填值，不把用户打回空白页。
"""

from __future__ import annotations

import uuid
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.urls import reverse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from catalog.models import CatalogState, Place
from planning import services as planning_services
from planning.calc_adapter import result_to_dict, run_calculation
from planning.errors import DomainError, InvalidInput
from planning.models import PlanMode, TripStatus
from planning.shortcuts import bool_field, handle_domain_errors, hhmm_field, int_field
from tripcalc import MODE_REMAINING

from . import services
from .models import RestFactKind, TripRestFact, TripVisit, VisitResult


def _new_request_key() -> str:
    return uuid.uuid4().hex


def _yuan(raw) -> int:
    try:
        amount = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        raise InvalidInput("金额请填写元，例如 30 或 30.00。") from None
    if not amount.is_finite() or amount < 0:
        raise InvalidInput("金额不能为负数。")
    return int((amount * 100).to_integral_value())


def _pending_order(trip) -> list[str]:
    return planning_services.pending_order(trip)


def _live_remaining(trip):
    """执行中行程的当前剩余核算（只读展示，不落库）。"""

    return planning_services.live_remaining(trip)


def _own_trip(request, pk):
    return planning_services.get_own_trip(request.user, pk)


def _context(request, trip: Trip) -> dict:
    adopted = trip.adopted_plan
    pending_activity = None
    if trip.current_activity_place_id:
        visit = trip.visits.filter(place_id=trip.current_activity_place_id).first()
        pending_activity = {
            "place": trip.current_activity_place,
            "visit": visit,
            "estimated_leave_sod": trip.estimated_leave_sod,
            "needs_forecast": trip.estimated_leave_sod is None,
        }
    from .quick import target
    from django.utils import timezone
    current_place,current_visit,current_stage=target(trip)
    visits=list(trip.visits.select_related('place'))
    by_code={v.place.code:v for v in visits}
    order=list(adopted.order) if adopted else []
    names=planning_services.place_name_map()
    names['CS-START-PRESET-01']='五一广场附近'
    segments=(adopted.result_snapshot or {}).get('segments',[]) if adopted else []
    stops=[]
    for code in order:
        visit=by_code.get(code)
        segment=next((s for s in segments if s.get('kind')=='visit' and s.get('node_id')==code),{})
        stops.append({'code':code,'name':names.get(code,code),'visit':visit,'start_sod':segment.get('start_sod'),'end_sod':segment.get('end_sod'),'must':code in (trip.current_condition.must_visit_codes if trip.current_condition else [])})
    pending=[s for s in stops if not s['visit'] or (s['visit'].result is None and s['visit'].leave_sod is None)]
    if trip.current_activity_place_id and trip.current_activity_place.code not in {s['code'] for s in pending}:
        pending.insert(0,{'code':trip.current_activity_place.code,'name':trip.current_activity_place.name,'visit':by_code.get(trip.current_activity_place.code)})
    stop_map={s['code']:s for s in stops}
    route_items=[]
    for segment in segments:
        item=dict(segment)
        if segment.get('kind')=='visit':item.update(stop_map.get(segment.get('node_id'),{}))
        elif segment.get('kind')=='drive':item['name']=names.get(segment.get('to_node_id'),segment.get('to_node_id'))
        else:item['name']=names.get(segment.get('node_id'),segment.get('node_id'))
        route_items.append(item)
    if not route_items:route_items=[dict(s,kind='visit') for s in stops]
    from maps.panels import panel_context
    from planning.guided_views import _map_payload
    position_codes = [trip.current_condition.origin.code, *trip.current_condition.candidate_codes] if trip.current_condition else []
    if trip.day_destination_id:
        position_codes.append(trip.day_destination.code)
    places = list(Place.objects.filter(kind="attraction", is_enabled=True))
    places_by_code = {p.code: p for p in places}
    route_place_codes: list[str] = []
    for code in order:
        if code in places_by_code and code not in route_place_codes:
            route_place_codes.append(code)
    if trip.current_activity_place_id:
        act_code = trip.current_activity_place.code
        if act_code in places_by_code and act_code not in route_place_codes:
            route_place_codes.insert(0, act_code)
    report_route_places = [places_by_code[c] for c in route_place_codes]
    report_route_code_set = set(route_place_codes)
    report_other_places = [p for p in places if p.code not in report_route_code_set]
    context = {
        'origin_label':names.get(trip.current_condition.origin.code,trip.current_condition.origin.name) if trip.current_condition else '',
        'route_stops':stops,'pending_stops':pending,'route_snapshot':adopted.result_snapshot if adopted else {},
        'route_items':route_items,
        'remaining_order':_pending_order(trip),
        'position_choices':list(Place.objects.filter(code__in=position_codes)),
        "quick_place":current_place,"quick_visit":current_visit,"quick_stage":current_stage,
        "historical_date":trip.trip_date!=timezone.localdate(),
        "trip": trip,
        "condition": trip.current_condition,
        "adopted": adopted,
        "plan_status": planning_services.current_plan_status(trip),
        "catalog_diff": planning_services.catalog_diff_for_plan(trip),
        "visits": visits,
        "payments": list(trip.payments.select_related("place")),
        "rest_facts": list(trip.rest_facts.all()),
        "corrections": list(trip.corrections.all()[:20]),
        "deviations": list(trip.deviations.all()),
        "remaining_result": _live_remaining(trip),
        "pending_activity": pending_activity,
        "request_key": _new_request_key(),
        "places": places,
        "report_route_places": report_route_places,
        "report_other_places": report_other_places,
        # 展示用名称映射：共享的 planning/_result.html 依赖它，执行结果不能只显示编码。
        # 覆盖全部景点（含已停用），纯展示、不影响可规划状态与候选筛选。
        "place_names": planning_services.place_name_map(),
        "visit_results": VisitResult.choices,
        "rest_kinds": RestFactKind.choices,
        "catalog_revision": CatalogState.current(),
        "form_values": {},
        "form_error": None,
    }
    map_payload = _map_payload(trip, order, plan=adopted)
    context.update(panel_context(payload=map_payload, data_url=reverse('execution:map_data', args=[trip.pk])))
    from planning.presentation import route_cards
    route_rows = route_cards(trip, adopted)
    if trip.status == TripStatus.IN_PROGRESS:
        map_points = {point['code']: point for point in map_payload['points'] if 'display_longitude' in point}
        payments_by_code = {payment.place.code: payment for payment in context["payments"]}
        for row in route_rows:
            row["payment"] = payments_by_code.get(row.get("code"))
            point = map_points.get(row.get('code'))
            if row.get('can_record') and point:
                from maps.providers import navigation_urls, user_provider
                provider = user_provider(request.user)
                row['navigation_urls'] = navigation_urls(point)
                row['navigation_url'] = row['navigation_urls'][provider]
                row['navigation_label'] = '百度导航' if provider == 'baidu' else '高德导航'
    context['route_rows'] = route_rows
    context['route_stop_count']=len(order)
    if adopted and trip.status != TripStatus.FINISHED:
        from sharing.services import publishable_plan

        try:
            publishable_plan(trip)
        except InvalidInput:
            pass
        else:
            context["show_share_route"] = True
    return context


@login_required
@handle_domain_errors
def detail(request, pk: int):
    trip = _own_trip(request, pk)
    template = "execution/detail.html"
    if request.GET.get("report") == "1" and trip.status == TripStatus.IN_PROGRESS:
        template = "execution/supplemental_report.html"
    return render(request, template, _context(request, trip))


@login_required
@handle_domain_errors
@require_POST
def start(request, pk: int):
    trip = _own_trip(request, pk)
    request_key = str(request.POST.get("request_key") or "")
    if not request_key:
        raise InvalidInput("缺少请求标识。")
    services.start_trip(
        user=request.user,
        trip=trip,
        expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
        request_key=request_key,
    )
    messages.success(request, "行程已开始。")
    return redirect("execution:detail", pk=trip.pk)


def _report_payload(request) -> dict:
    payment_yuan = str(request.POST.get("payment_yuan") or "").strip()
    current=hhmm_field(request.POST,"current","当前时刻",required=False)
    if request.POST.get('compact_report') and current is None:
        from django.utils import timezone
        trip=_own_trip(request,request.resolver_match.kwargs['pk'])
        now=timezone.localtime()
        clock=now.hour*3600+now.minute*60+now.second
        if trip.reported_current_sod is not None:
            current=trip.reported_current_sod
        elif trip.current_condition_id and trip.current_condition.depart_sod is not None:
            current=trip.current_condition.depart_sod
        else:
            current=clock
    if request.POST.get('record_payment') and not payment_yuan and not bool_field(request.POST,'payment_unknown'):
        raise InvalidInput('请填写已付门票金额，或勾选金额未知。')
    return {
        "current_sod": current,
        "current_location_code": request.POST.get("current_location_code") or None,
        "place_code": request.POST.get("place_code") or None,
        "arrive_sod": hhmm_field(request.POST, "arrive", "实际到达", required=False),
        "visit_start_sod": hhmm_field(request.POST, "visit_start", "实际游览开始", required=False),
        "leave_sod": hhmm_field(request.POST, "leave", "实际离开", required=False),
        "estimated_leave_sod": hhmm_field(request.POST, "estimated_leave", "预计离开", required=False),
        "result": request.POST.get("result") or None,
        "payment_cents": _yuan(payment_yuan) if payment_yuan else None,
        "payment_unknown": bool_field(request.POST, "payment_unknown"),
        "rest_start_sod": hhmm_field(request.POST, "rest_start", "休息开始", required=False),
        "rest_end_sod": hhmm_field(request.POST, "rest_end", "休息结束", required=False),
        "rest_kind": request.POST.get("rest_kind") or None,
        "rest_note": request.POST.get("rest_note") or "",
    }


@login_required
@handle_domain_errors
@require_POST
def report(request, pk: int):
    trip = _own_trip(request, pk)
    request_key = str(request.POST.get("request_key") or "")
    try:
        if not request_key:
            raise InvalidInput("缺少请求标识。")
        services.report_facts(
            user=request.user,
            trip=trip,
            expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
            request_key=request_key,
            data=_report_payload(request),
        )
    except DomainError as exc:
        trip.refresh_from_db()
        context = _context(request, trip)
        context["form_values"] = request.POST
        context["form_error"] = {"code": exc.code, "message": exc.message, "detail": exc.detail}
        template = "execution/supplemental_report.html" if request.POST.get("supplemental_report") == "1" else "execution/detail.html"
        return render(request, template, context, status=exc.http_status)
    messages.success(request, "已保存。")
    return redirect("execution:detail", pk=trip.pk)


@login_required
@handle_domain_errors
@require_POST
def correct(request, pk: int):
    trip = _own_trip(request, pk)
    request_key = str(request.POST.get("request_key") or "")
    target = str(request.POST.get("target") or "")
    field = str(request.POST.get("field") or "")
    raw = request.POST.get("new_value")
    try:
        if not request_key:
            raise InvalidInput("缺少请求标识。")
        if field in {"arrive_sod", "visit_start_sod", "leave_sod", "start_sod", "end_sod"}:
            raw = hhmm_field(request.POST, "new_value", "新值", required=False)
        elif field == "amount_cents":
            text = str(request.POST.get("new_value") or "").strip()
            raw = _yuan(text) if text else None
        services.correct_fact(
            user=request.user,
            trip=trip,
            expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
            request_key=request_key,
            data={
                "target": target,
                "target_id": int_field(request.POST, "target_id", "目标记录"),
                "field": field,
                "new_value": raw,
                "reason": request.POST.get("reason") or "",
            },
        )
    except DomainError as exc:
        trip.refresh_from_db()
        context = _context(request, trip)
        context["form_values"] = request.POST
        context["form_error"] = {"code": exc.code, "message": exc.message, "detail": exc.detail}
        return render(request, "execution/detail.html", context, status=exc.http_status)
    messages.success(request, "已更正。")
    return redirect("execution:detail", pk=trip.pk)


@login_required
@handle_domain_errors
@require_POST
def finish(request, pk: int):
    trip = _own_trip(request, pk)
    request_key = str(request.POST.get("request_key") or "")
    if not request_key:
        raise InvalidInput("缺少请求标识。")
    services.finish_trip(
        user=request.user,
        trip=trip,
        expected_revision=int_field(request.POST, "expected_revision", "预期修订号"),
        request_key=request_key,
    )
    messages.success(request, "行程已结束。")
    return redirect("execution:detail", pk=trip.pk)


@login_required
@handle_domain_errors
def idem(request, pk: int, scope: str, key: str):
    trip = _own_trip(request, pk)
    payload = services.idempotent_result(user=request.user, trip=trip, scope=scope, key=key)
    return JsonResponse(payload, json_dumps_params={"ensure_ascii": False})


__all__ = ["detail", "start", "report", "correct", "finish", "idem", "TripVisit", "TripRestFact"]


@login_required
@handle_domain_errors
@require_POST
def quick_action(request,pk):
    trip=_own_trip(request,pk)
    try:
        from . import quick
        key=str(request.POST.get('request_key') or '')
        if not key or len(key)>80:raise InvalidInput('请刷新后重试。')
        quick.record(user=request.user,trip=trip,expected_revision=int_field(request.POST,'expected_revision','进度版本'),key=key,
            action=request.POST.get('quick_action'),place_code=request.POST.get('place_code'),event_sod=hhmm_field(request.POST,'event_time','实际时间',required=False))
    except DomainError as exc:
        trip.refresh_from_db();context=_context(request,trip)
        context.update(form_values=request.POST,form_error={'code':exc.code,'message':exc.message,'detail':exc.detail})
        return render(request,'execution/detail.html',context,status=exc.http_status)
    messages.success(request,'进度已更新。')
    return redirect('execution:detail',pk=pk)


@login_required
@handle_domain_errors
def map_data(request,pk):
    from planning.guided_views import _map_payload
    trip=_own_trip(request,pk)
    plan = trip.adopted_plan
    return JsonResponse({'ok': True, 'payload': _map_payload(trip, list(plan.order) if plan else [], plan=plan)})


@login_required
@handle_domain_errors
@require_POST
def adjust(request,pk):
    from .adjustment import preview_adjustment
    trip=_own_trip(request,pk)
    try:
        key=str(request.POST.get('request_key') or '')
        if not key or len(key)>80:raise InvalidInput('请刷新后重试。')
        preview=preview_adjustment(user=request.user,trip=trip,
            expected_revision=int_field(request.POST,'expected_revision','进度版本'),key=key,
            location_code=request.POST.get('location_code'),
            current_sod=hhmm_field(request.POST,'adjust_time','当前时间',required=False),
            estimated_leave=hhmm_field(request.POST,'adjust_leave','预计离开时间',required=False),
            skip_codes=request.POST.getlist('skip_codes'))
    except DomainError as exc:
        trip.refresh_from_db();context=_context(request,trip)
        context.update(form_values=request.POST,form_error={'code':exc.code,'message':exc.message,'detail':exc.detail},adjust_error=True,skip_codes=request.POST.getlist('skip_codes'))
        context['adjustment_receipt'] = exc.detail.get('saved_execution_facts')
        if request.POST.get('return_to') == 'assistant':
            from planning.assistant_views import render_adjustment_failure
            return render_adjustment_failure(request, trip, context, status=exc.http_status)
        return render(request,'execution/detail.html',context,status=exc.http_status)
    return redirect('planning:guided_result',pk=pk)
