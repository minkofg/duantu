"""User-confirmed quick actions adapt to the existing fact reporting service."""
from django.utils import timezone
from planning.errors import InvalidInput, StateNotAllowed
from planning.idempotency import run_idempotent
from catalog.models import Place
from .models import TripVisit
from . import services


def target(trip):
    visits={v.place.code:v for v in trip.visits.select_related('place')}
    if trip.current_activity_place_id:
        place=trip.current_activity_place
        visit=visits.get(place.code)
        if visit and visit.is_in_progress:return place,visit,'visiting'
    for code in (trip.adopted_plan.order if trip.adopted_plan else []):
        visit=visits.get(code)
        if visit and (visit.leave_sod is not None or visit.result is not None):continue
        place=visit.place if visit else Place.objects.filter(code=code).first()
        if place:return place,visit,('visiting' if visit and visit.visit_start_sod is not None else 'arrived' if visit and visit.arrive_sod is not None else 'travelling')
    return None,None,'returning'


def record(*,user,trip,expected_revision,key,action,place_code,event_sod=None):
    if action not in {'arrive','start','complete','left'}:raise InvalidInput('请选择有效操作。')
    payload={'action':action,'place':place_code,'event_sod':event_sod}
    def apply(_):
        trip.refresh_from_db()
        if trip.status!='in_progress':raise StateNotAllowed('请先开始行程。')
        place,visit,stage=target(trip)
        if action in {'complete','left'}:
            order=list(trip.adopted_plan.order) if trip.adopted_plan else []
            if trip.current_activity_place_id:order.append(trip.current_activity_place.code)
            place=Place.objects.filter(code=place_code,code__in=order,kind='attraction').first()
            if not place:raise InvalidInput('请选择路线中的景点。')
            visit=trip.visits.filter(place=place).first()
            if visit and (visit.leave_sod is not None or visit.result is not None):
                raise InvalidInput('这个景点已有结束记录，请使用更正入口。')
            if trip.current_activity_place_id and trip.current_activity_place_id!=place.pk:
                raise InvalidInput('请先确认当前游览的结果，再记录其他景点。')
        else:
            if not place or place.code!=place_code:raise InvalidInput('当前景点已变化，请刷新后重试。')
            allowed={'travelling':{'arrive'},'arrived':{'start'}}
            if action not in allowed.get(stage,set()):raise InvalidInput('进度已变化，请按当前显示的操作继续。')
        now=timezone.localtime();today=now.date();clock=now.hour*3600+now.minute*60+now.second
        if event_sod is None:
            if trip.trip_date==today:
                when=clock
            else:
                segments=(trip.adopted_plan.result_snapshot or {}).get('segments',[]) if trip.adopted_plan else []
                segment=next(
                    (
                        s for s in segments
                        if s.get('kind') in ('visit','fixed_activity')
                        and s.get('node_id')==place.code
                        and s.get('end_sod') is not None
                    ),
                    None,
                )
                when=segment['end_sod'] if segment else max(trip.reported_current_sod or 0,clock)
            if visit is not None:
                for prior in (visit.arrive_sod,visit.visit_start_sod):
                    if prior is not None:
                        when=max(when,prior)
        else:
            when=event_sod
        current=max(trip.reported_current_sod or 0,when)
        data={'place_code':place.code,'current_sod':current,'current_location_code':place.code}
        if action=='arrive':data['arrive_sod']=when
        elif action=='start':data['visit_start_sod']=when
        else:data.update(leave_sod=when,result='completed' if action=='complete' else 'left_early')
        response,_=services.report_facts(user=user,trip=trip,expected_revision=expected_revision,request_key='quick-'+key[:65],data=data)
        return response
    return run_idempotent(owner=user,scope=f'quick-execution:{trip.pk}',key=key,payload=payload,action=apply)
