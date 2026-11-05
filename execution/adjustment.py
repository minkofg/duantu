"""Confirm the current position only when a user asks to change the route."""
from django.utils import timezone
from planning import services as planning
from planning.errors import DomainError, InvalidInput, StateNotAllowed
from planning.idempotency import run_idempotent
from . import services


def preview_adjustment(*,user,trip,expected_revision,key,location_code,current_sod,estimated_leave,skip_codes):
    intent={'location':location_code,'time':current_sod,'leave':estimated_leave,'skip':sorted(set(skip_codes))}

    def confirm(_):
        trip.refresh_from_db()
        if trip.status!='in_progress' or not trip.current_condition:
            raise StateNotAllowed('请先开始行程，再调整剩余安排。')
        condition=trip.current_condition
        locations = [condition.origin.code, *condition.candidate_codes]
        if trip.day_destination_id:
            locations.append(trip.day_destination.code)
        if location_code not in locations:
            raise InvalidInput('请选择本次行程中的当前位置。')
        pending=planning.pending_order(trip)
        skipped=set(skip_codes)
        if not skipped<=set(pending):raise InvalidInput('可跳过的景点已变化，请刷新后重试。')
        if skipped & set(condition.must_visit_codes):raise InvalidInput('该景点设为必去，请先修改行程要求。')
        now=timezone.localtime();clock=now.hour*3600+now.minute*60+now.second
        when=current_sod
        if when is None:
            if trip.reported_current_sod is not None:
                when=trip.reported_current_sod
            elif condition.depart_sod is not None:
                when=condition.depart_sod
            else:
                when=clock
        data={'current_sod':when,'current_location_code':location_code}
        if trip.current_activity_place_id:
            if location_code!=trip.current_activity_place.code:
                raise InvalidInput('请先确认当前景点的游览结果，再从其他位置重新安排。')
            if estimated_leave is None:raise InvalidInput('请填写预计离开时间。')
            data.update(place_code=location_code,estimated_leave_sod=estimated_leave)
        elif estimated_leave is not None:
            data['ready_sod']=estimated_leave
        response,_=services.report_facts(
            user=user,
            trip=trip,
            expected_revision=expected_revision,
            request_key='position-'+key[:65],
            data=data,
            allow_reanchor_current=current_sod is not None,
        )
        return {'revision':response['trip_revision'],'order':[c for c in pending if c not in skipped]}

    confirmed,_=run_idempotent(owner=user,scope=f'execution-position:{trip.pk}',key=key,payload=intent,action=confirm)
    trip.refresh_from_db()
    try:
        return planning.create_preview(trip=trip,expected_revision=confirmed['revision'],order=confirmed['order'],request_key=key)
    except DomainError as exc:
        trip.refresh_from_db()
        exc.detail['saved_execution_facts'] = {
            'location': trip.reported_location.name if trip.reported_location_id else '',
            'current_sod': trip.reported_current_sod,
            'estimated_leave_sod': trip.estimated_leave_sod,
            'revision': confirmed['revision'],
        }
        raise
