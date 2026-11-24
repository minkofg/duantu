"""Single-page confirmation; existing services still own calculation and adoption."""
import uuid
from dataclasses import replace
from decimal import InvalidOperation
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.shortcuts import render, redirect
from django.utils import timezone
from django.http import QueryDict
from catalog.presentation import planning_catalogs
from catalog.models import Place, Tag
from . import services, views
from .models import Trip
from .errors import DomainError, InvalidInput
from .shortcuts import handle_domain_errors, hhmm_field, int_field
from .idempotency import run_idempotent

@login_required
@handle_domain_errors
def plan(request, pk=None):
    trip = services.get_own_trip(request.user, pk) if pk else None
    condition = trip.current_condition if trip else None
    reference_order = list(trip.reference_order) if trip else []
    groups = planning_catalogs()
    dataset_id = condition.origin.dataset_id if condition else None
    if dataset_id is None and reference_order:
        dataset_id = Place.objects.filter(code__in=reference_order).values_list('dataset_id', flat=True).first()
    preferred_groups = [g for g in groups if g['dataset'].pk == dataset_id] if dataset_id else []
    groups = preferred_groups or [g for g in groups if not g['is_synthetic']] or groups
    origins = [p for g in groups for p in g['origins']]
    choices = [p for g in groups for p in g['attractions']]
    if trip and trip.multiday_id and condition:
        origins = [condition.origin]
        choices = [place for place in choices if place.code in condition.candidate_codes]
    available = {p.code for p in choices}
    reference_rank = {code: index for index, code in enumerate(reference_order)}
    choices.sort(key=lambda place: reference_rank.get(place.code, len(reference_rank)))
    missing_codes = [code for code in reference_order if code not in available]
    missing_names = dict(Place.objects.filter(code__in=missing_codes).values_list('code', 'name'))
    missing = [missing_names.get(code, '已移除的景点') for code in missing_codes]
    values = request.POST if request.method == 'POST' else QueryDict('',mutable=True)
    if request.method != 'POST' and condition:
        values.setlist('interest_tags',condition.interest_tags)
        values.setlist('rest_node_codes',condition.rest_node_codes)
        if condition.rest_intervals:
            values['rest_enabled']='on'
            values.setlist('rest_start',[f'{v[0]//3600:02d}:{v[0]%3600//60:02d}' for v in condition.rest_intervals])
            values.setlist('rest_end',[f'{v[1]//3600:02d}:{v[1]%3600//60:02d}' for v in condition.rest_intervals])
    error = ''
    key = values.get('request_key') or uuid.uuid4().hex
    selected = values.getlist('candidate_codes') if request.method == 'POST' else (
        condition.candidate_codes if condition else [code for code in reference_order if code in available]
    )
    must = values.getlist('must_visit_codes') if request.method == 'POST' else (condition.must_visit_codes if condition else [])
    reserved = values.getlist('reservation_codes') if request.method == 'POST' else (condition.reserved_codes if condition else [])
    strategy = values.get('strategy', 'reference' if reference_order else 'ga')
    if request.method == 'POST':
        try:
            key = str(request.POST.get('request_key') or '')
            if not key or len(key)>80: raise InvalidInput('请求标识缺失，请刷新后重新提交。')
            if strategy not in ('ai', 'ga') and not (strategy == 'reference' and reference_order):
                raise InvalidInput('请选择有效的规划方式。')
            day = views._parse_date(values.get('trip_date'))
            payload = {'origin_code': values.get('origin_code'),
                'depart_sod': hhmm_field(values,'depart','出发时间'),
                'deadline_sod': hhmm_field(values,'deadline','返程时间'),
                'budget_cents': views._yuan_to_cents(values.get('budget_yuan')),
                'candidate_codes': selected, 'must_visit_codes': must,
                'interest_tags': values.getlist('interest_tags'), 'reservation_codes':reserved,
                'rest_node_codes': values.getlist('rest_node_codes') if values.get('rest_enabled') else [], 'rest_intervals': views._rest_intervals_from_post(values) if values.get('rest_enabled') else []}
            if not selected: raise InvalidInput('请至少选择一个本次候选景点。')
            preview_trip = trip or Trip(owner=request.user,trip_date=day,name='新行程')
            services.parse_condition_input(trip=preview_trip,data=payload,trip_date=day)
            intent = {'conditions':payload,'date':str(day),'name':values.get('name',''),'trip':pk,'revision':values.get('expected_revision',''),'strategy':strategy}
            def save(_):
                current = services.get_own_trip(request.user,pk) if pk else Trip.objects.create(owner=request.user,trip_date=day,name=(values.get('name') or f'{day} 长沙一日游')[:80])
                revision = int(values.get('expected_revision',0)) if pk else current.revision
                if pk and values.get('name') and values.get('name') != current.name:
                    services.update_trip_basics(trip=current,expected_revision=revision,name=values.get('name'),trip_date=day)
                    current.refresh_from_db();revision=current.revision
                services.confirm_conditions(user=request.user,trip=current,expected_revision=revision,data=payload,trip_date=day)
                current.refresh_from_db()
                return {'trip_id':current.pk,'revision':current.revision}
            saved,_ = run_idempotent(owner=request.user,scope='guided-plan',key=key,payload=intent,action=save)
            current = services.get_own_trip(request.user,saved['trip_id'])
            if strategy == 'reference':
                order = sorted(dict.fromkeys(selected), key=lambda code: reference_rank.get(code, len(reference_rank)))
                try:
                    services.create_preview(
                        trip=current, expected_revision=saved['revision'], order=order, request_key='guided-'+key[:65],
                    )
                except DomainError:
                    current.refresh_from_db()
                    trip, key = current, uuid.uuid4().hex
                    raise
                return redirect('planning:guided_result', pk=current.pk)
            post = request.POST.copy();post['expected_revision']=str(saved['revision']);post['request_key']='guided-'+key[:65]
            original = request.POST
            try:
                request.POST=post
                response = (views.ai_search if strategy=='ai' else views.ga_search)(request,current.pk)
                list(messages.get_messages(request))
            finally:request.POST=original
            return redirect('planning:guided_result',pk=current.pk)
        except (DomainError,ValueError,InvalidOperation,OverflowError) as exc:
            error = getattr(exc,'message',str(exc)) if isinstance(exc,DomainError) else '请检查日期、时间和预算格式。'
    for place in choices: place.version=place.latest_version()
    origin = values.get('origin_code') or (condition.origin.code if condition else (origins[0].code if origins else ''))
    def clock(seconds):return f'{seconds//3600:02d}:{seconds%3600//60:02d}'
    return render(request,'planning/guided_plan.html',{'trip':trip,'plan_name':values.get('name',trip.name if trip else ''),'places':choices,'origins':origins,'selected':selected,'must':must,'reserved':reserved,'origin_code':origin,'tags':Tag.objects.filter(is_active=True),'values':values,'day':values.get('trip_date') or (trip.trip_date.isoformat() if trip else timezone.localdate().isoformat()),'depart':values.get('depart') or (clock(condition.depart_sod) if condition else '09:00'),'deadline':values.get('deadline') or (clock(condition.deadline_sod) if condition else '18:00'),'budget':values.get('budget_yuan') or (str(condition.budget_cents/100) if condition else '100'),'request_key':key,'error':error,'interest_values':values.getlist('interest_tags'),'rest_slots':list(zip(values.getlist('rest_start'),values.getlist('rest_end'))) or [('', '')],'rest_node_codes':values.getlist('rest_node_codes') if request.method=='POST' else (condition.rest_node_codes if condition else []), 'reference_order':reference_order,'missing_reference_places':missing,'strategy':strategy})

@login_required
@handle_domain_errors
def result(request,pk):
    trip=services.get_own_trip(request.user,pk)
    if not trip.current_condition:return redirect('planning:guided_edit',pk=pk)
    context=views._workbench_context(request,trip)
    context.pop('trip_catalog_note',None)
    context['place_names']['CS-START-PRESET-01']='五一广场附近'
    preview = _requested_preview(request, trip)
    if preview:
        context['latest_preview'] = preview
    display = _display_plan(trip, preview)
    context.update(display)
    from .presentation import route_cards, route_feedback
    context['route_rows']=route_cards(trip,display['display_plan'])
    context['route_stop_count']=len(display['display_order'])
    context['origin_label']=context['place_names'].get(trip.current_condition.origin.code,trip.current_condition.origin.name)
    from maps.panels import panel_context
    from django.urls import reverse
    map_url = reverse('planning:guided_map', args=[pk])
    if preview:
        map_url += f'?preview_id={preview.pk}'
    context.update(panel_context(
        payload=_map_payload(trip, display['display_order'], plan=display['display_plan']),
        data_url=map_url,
    ))
    if preview and not preview.is_valid:
        context['preview_error'] = preview.invalid_reason or '这份预览已失效，请重新调整。'
    if trip.status == 'not_started':
        latest_run = trip.search_runs.filter(condition_version=trip.current_condition).first()
        if latest_run and display['latest_result'] and latest_run.best_order != display['display_order']:
            latest_run = None
        context['omitted_places'], context['planning_conflicts'] = route_feedback(
            trip.current_condition, display['latest_result'], display['display_order'], latest_run, context['place_names'],
        )
    return render(request,'planning/guided_result.html',context)

@login_required
@handle_domain_errors
def adopt(request, pk):
    response=views.adopt(request,pk)
    if response.status_code==302:list(messages.get_messages(request))
    if response.status_code==302 and services.get_own_trip(request.user,pk).status=='in_progress':
        return redirect('execution:detail',pk=pk)
    return redirect('planning:guided_result',pk=pk) if response.status_code==302 else response


def _requested_preview(request, trip):
    if 'preview_id' in request.GET:
        preview_id = int_field(request.GET, 'preview_id', '预览编号')
        return services.get_own_preview(request.user, trip, preview_id)
    return None


def _display_plan(trip, requested_preview=None):
    status=services.current_plan_status(trip)
    adopted_current=bool(trip.adopted_plan and not any(status.get(k) for k in ('condition_stale','catalog_stale','condition_date_stale','execution_updated')) and status.get('current_formally_passed'))
    preview=trip.previews.order_by('-created_at').first()
    is_preview=bool(preview and preview.is_valid)
    chosen=requested_preview or (preview if is_preview else (trip.adopted_plan if adopted_current or trip.status in ('in_progress','finished') else None))
    return {'latest_result':chosen.result_snapshot if chosen else {},'display_order':list(chosen.order) if chosen else [],'adopted_current':adopted_current,'is_route_preview':bool(requested_preview or is_preview),'display_plan':chosen}

def _map_payload(trip, order, *, plan=None):
    from maps.geometry import add_plan_paths
    from maps import places
    condition = plan.condition_version if plan else trip.current_condition
    origin_code = condition.origin.code if condition else None
    points = places.points_for_codes(order, origin_code=origin_code)
    position = (plan.result_snapshot or {}).get('adjustment_position') if plan else None
    current = Place.objects.filter(pk=position['reported_location_id']).first() if position else (
        trip.reported_location if trip.status == 'in_progress' else None
    )
    destination = getattr(trip, 'day_destination', None)
    if destination:
        points = [replace(point, kind='origin') if point.code == origin_code else point for point in points]
        if destination.code != origin_code:
            points.append(places.point_from_place(destination))
    if current and current.code not in {point.code for point in points}:
        points.append(places.point_from_place(current))
    payload = places.build_map_payload(points=points)
    for point in payload['points']:
        if point['code'] == 'CS-START-PRESET-01':
            point['name'] = '五一广场附近'
        if current and point['code'] == current.code and point['kind'] != 'origin':
            point['is_current'] = True
    if plan:
        add_plan_paths(payload, plan)
    return payload

@login_required
@handle_domain_errors
def map_data(request,pk):
    from django.http import JsonResponse
    trip=services.get_own_trip(request.user,pk)
    display = _display_plan(trip, _requested_preview(request, trip))
    return JsonResponse({'ok': True, 'payload': _map_payload(trip, display['display_order'], plan=display['display_plan'])})
