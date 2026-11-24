"""Preview and apply a reference position for an in-progress route."""

from copy import copy

from django.utils import timezone

from catalog.models import Place
from planning import services as planning
from planning.errors import InvalidInput, StateNotAllowed
from planning.models import TripStatus

from .services import _format_sod, _latest_actual_sod, _opt_sod


def preview_adjustment(*, trip, expected_revision, key, location_code, current_sod, estimated_leave, skip_codes):
    intent = {
        "location": location_code,
        "time": current_sod,
        "leave": estimated_leave,
        "skip": sorted(set(skip_codes)),
    }
    return planning.create_preview(trip=trip, expected_revision=expected_revision,
                                   order=[], request_key=key, adjustment=intent)


def prepare_adjustment(trip, intent):
    if trip.status != TripStatus.IN_PROGRESS or not trip.current_condition_id:
        raise StateNotAllowed("请先开始行程，再调整剩余安排。")
    condition = trip.current_condition
    locations = {condition.origin.code, *condition.candidate_codes}
    if trip.day_destination_id:
        locations.add(trip.day_destination.code)
    location = intent["location"]
    if location not in locations:
        raise InvalidInput("请选择本次行程中的当前位置。")
    place = Place.objects.get(code=location)
    pending = planning.pending_order(trip)
    skipped = set(intent["skip"])
    if not skipped <= set(pending):
        raise InvalidInput("可跳过的景点已变化，请刷新后重试。")
    if skipped.intersection(condition.must_visit_codes):
        raise InvalidInput("该景点设为必去，请先修改行程要求。")

    when = _opt_sod(intent["time"], "当前时刻")
    if when is not None:
        latest_actual = _latest_actual_sod(trip)
        if latest_actual is not None and when < latest_actual:
            raise InvalidInput(
                f"当前时间不能早于已记录的实际游览或休息时刻（{_format_sod(latest_actual)}）。"
            )
    else:
        when = trip.reported_current_sod
        if when is None:
            when = condition.depart_sod
        if when is None:
            now = timezone.localtime()
            when = now.hour * 3600 + now.minute * 60 + now.second

    active = trip.current_activity_place_id
    leave = _opt_sod(intent["leave"], "预计离开" if active else "预计出发时间")
    if active:
        if active != place.pk:
            raise InvalidInput("请先确认当前景点的游览结果，再从其他位置重新安排。")
        if leave is None:
            raise InvalidInput("请填写预计离开时间。")
    if leave is not None and leave < when:
        raise InvalidInput("预计离开不能早于当前时刻。" if active else "预计出发时间不能早于当前时间。")

    position = {"reported_location_id": place.pk, "reported_current_sod": when, "estimated_leave_sod": leave}
    return [code for code in pending if code not in skipped], position


def projected_trip(trip, position):
    projected = copy(trip)
    for field, value in position.items():
        setattr(projected, field, value)
    return projected
