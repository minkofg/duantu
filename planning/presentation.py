"""Read-only route cards shared by the result and day views."""
from catalog.media import CITY_PHOTO, place_photo
from catalog.models import Place, PlaceVersion
from catalog.reviews import can_post_review


def route_feedback(condition, result, display_order, search_run, names):
    """Translate recorded evidence into repair links for the current conditions."""
    snapshot = (search_run.input_snapshot or {}) if search_run else {}
    blockers = dict(snapshot.get('node_blocks', []))
    reserved = set(snapshot.get('reservation_ids', []))
    reservation_needed = {
        node['node_id'] for node in snapshot.get('nodes', [])
        if node.get('requires_reservation') and node['node_id'] not in reserved
    }
    guidance = {
        'PLACE_RULES_UNKNOWN': ('预约要求待核实', '核实预约', 'reservation-{}'),
        'RESERVATION_NOT_CONFIRMED': ('尚未确认预约', '修改预约', 'reservation-{}'),
        'PLACE_CLOSED_ON_DATE': ('所选日期闭馆', '修改日期', 'trip-date'),
        'DATE_WINDOW_PENDING': ('所选日期的开放时间待核实', '修改日期', 'trip-date'),
        'VISIT_WINDOW_IMPOSSIBLE': ('这条路线排不进景点的开放时间', '调整景点', 'place-{}'),
        'LAST_ENTRY_EXCEEDED': ('预计到达时已停止入场', '调整景点', 'place-{}'),
        'ENTRY_WINDOW_MISSED': ('预计到达时错过入场时段', '调整景点', 'place-{}'),
        'CATALOG_NOT_PLANNABLE': ('当前资料暂不可用于规划', '修改景点', 'trip-requirements'),
        'BUDGET_EXCEEDED': ('门票合计超出预算', '修改预算', 'trip-budget'),
        'DEADLINE_EXCEEDED': ('预计无法在截止时间前返回', '修改返程时间', 'trip-deadline'),
    }

    def row(code, reason):
        text, action, anchor = guidance.get(reason, ('本次未排入这条路线', '调整景点', 'place-{}'))
        return {'name': names.get(code, '景点') if code else '', 'text': text, 'action': action,
                'anchor': anchor.format(code) if code or '{}' not in anchor else 'trip-requirements'}

    if result.get('formally_passed'):
        omitted = []
        for code in condition.candidate_codes:
            if code in display_order:
                continue
            reason = blockers.get(code, {}).get('code')
            if not reason and code in reservation_needed:
                reason = 'RESERVATION_NOT_CONFIRMED'
            omitted.append(row(code, reason))
        return omitted, []

    failure = result or (search_run.best_result or {} if search_run else {})
    conflicts = []
    seen = set()
    for conflict in failure.get('conflicts', []):
        code, reason = conflict.get('node_id'), conflict.get('code')
        if reason in guidance and (code, reason) not in seen:
            conflicts.append(row(code, reason))
            seen.add((code, reason))
    return [], conflicts


def route_cards(trip, plan):
    if plan is None:
        return []
    result = plan.result_snapshot or {}
    codes = set(plan.order)
    codes.update(s.get('node_id') for s in result.get('segments', []) if s.get('node_id'))
    places = {p.code: p for p in Place.objects.filter(code__in=codes).prefetch_related('tags')}
    versions = PlaceVersion.objects.in_bulk((plan.used_versions or {}).values())
    visits = {v.place.code: v for v in trip.visits.select_related('place')}
    names = {p.code: p.name for p in places.values()}
    names['CS-START-PRESET-01'] = '五一广场附近'
    condition = plan.condition_version
    names.setdefault(condition.origin.code, condition.origin.name)
    must = set(condition.must_visit_codes)
    rows = []
    for segment in result.get('segments', []):
        row = dict(segment)
        code = segment.get('node_id')
        row['duration'] = max(0, (segment.get('end_sod') or 0) - (segment.get('start_sod') or 0))
        if segment.get('kind') in ('visit', 'fixed_activity'):
            place = places.get(code)
            visit = visits.get(code)
            ended = bool(visit and (visit.result is not None or visit.leave_sod is not None))
            row.update(code=code, name=names.get(code, code), place=place,
                       version=versions.get((plan.used_versions or {}).get(code)),
                       number=(list(plan.order).index(code) + 1) if code in plan.order else None,
                       must=code in must, visit=visit,
                       can_record=trip.status == 'in_progress' and not ended,
                       can_skip=trip.status == 'in_progress' and not ended and visit is None and code in plan.order and code not in must,
                       can_review=bool(place and can_post_review(place)))
        else:
            row['name'] = names.get(segment.get('to_node_id') or code, segment.get('to_node_id') or code)
        rows.append(row)
    return rows


def _cover_for_order(order):
    for code in order:
        photo = place_photo(code)
        if photo:
            return photo
    return CITY_PHOTO


def trip_cover(trip):
    if trip.adopted_plan:
        return _cover_for_order(trip.adopted_plan.order)
    if trip.current_condition:
        return _cover_for_order(trip.current_condition.candidate_codes)
    return CITY_PHOTO


def multiday_cover(plan):
    return _cover_for_order(code for day in plan.days for code in day.get("order", []))
