"""将有序路线按日期与固定过夜基点分配到多日行程中。"""

from dataclasses import replace
from contextlib import nullcontext
from datetime import timedelta
from functools import lru_cache
from secrets import randbelow
from types import SimpleNamespace
from time import perf_counter
from uuid import uuid4

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from catalog.models import CatalogState
from routesearch.engine import Engine
from routesearch.evaluate import RouteEvaluator
from routesearch.model import SearchInput, SearchParams
from tripcalc import CalcResult, Conflict, MODE_INITIAL, calculate

from . import calc_adapter, management_metrics, services
from .errors import CatalogUpdated, InvalidInput, StateNotAllowed
from .idempotency import run_idempotent
from .models import MultiDayPlan, Trip, TripStatus

MAX_DAYS = 14
SEARCH_PARAMS = SearchParams(population=32, max_generations=20, max_submissions=640)


def _sod(value):
    return value.hour * 3600 + value.minute * 60 + value.second


def _prepare_days(*, spec, origin, lodging, candidates):
    from .dates import planning_date
    start, end = planning_date(spec["start_date"]), planning_date(spec["end_date"])
    count = (end - start).days + 1
    if not 2 <= count <= MAX_DAYS:
        raise InvalidInput(f"请选择 2 至 {MAX_DAYS} 天的跨日行程。")
    if any(place.dataset_id != origin.dataset_id or place.is_synthetic != origin.is_synthetic
           for place in (lodging, *candidates)):
        raise InvalidInput("出发点、住宿地与景点必须来自同一组可规划资料。")
    codes = tuple(place.code for place in candidates)
    if lodging.code in codes or origin.code in codes:
        raise InvalidInput("请选择住宿地和出发点以外的游览景点。")
    if not codes:
        raise InvalidInput("请至少选择一个想去的景点。")
    if not set(spec["required"]) <= set(codes):
        raise InvalidInput("必去景点必须来自本次候选。")
    booked_codes = {code for reserved in spec["reservations"].values() for code in reserved}

    prepared = []
    for index in range(count):
        day = start + timedelta(days=index)
        departing = origin if index == 0 else lodging
        destination = origin if index == count - 1 else lodging
        depart = _sod(spec["depart"] if index == 0 else spec["daily_depart"])
        deadline = _sod(spec["deadline"] if index == count - 1 else spec["daily_deadline"])
        if depart > deadline:
            raise InvalidInput(f"{day} 的出发时间晚于到达截止。")
        reserved = tuple(spec["reservations"].get(day.isoformat(), ()))
        trip = SimpleNamespace(pk=None, trip_date=day, day_destination=destination)
        condition = SimpleNamespace(
            trip=trip, origin=departing, trip_date=day, depart_sod=depart,
            deadline_sod=deadline, budget_cents=spec["budget_cents"],
            candidate_codes=codes, must_visit_codes=(), interest_tags=spec["interest_tags"],
            rest_intervals=(), rest_node_codes=(),
            reservation_statements={"date": day.isoformat(), "places": list(reserved)},
        )
        snapshot = calc_adapter.build_snapshot(condition=condition, order=codes)
        request = calc_adapter.build_request(
            trip=trip, condition=condition, order=(), snapshot=snapshot, mode=MODE_INITIAL,
        )
        readiness = calc_adapter.readiness_conflicts(
            order=codes, origin_code=departing.code, trip_date=day, used_versions=snapshot.used_versions,
            confirmed_reservation_codes=reserved, candidate_codes=codes,
            window_resolutions=snapshot.window_resolutions,
        )
        blocked = {item["node_id"] for item in readiness if item.get("node_id")}
        blocked.update(booked_codes.difference(reserved))
        if any(not item.get("node_id") for item in readiness) or departing.code in blocked:
            raise InvalidInput(f"{day} 的出发或交通资料需要重新核实。")
        prepared.append((day, departing, destination, snapshot, request, blocked))
    return prepared


def _evaluator(days, search_input):
    required = set(search_input.must_visit_ids)
    allocation_scores = {}

    @lru_cache(maxsize=4096)
    def calculate_day(day_index, order):
        _, _, _, _, request, blocked = days[day_index]
        if blocked.intersection(order):
            return None
        result = calculate(replace(request, order=order))
        return result if result.formally_passed else None

    def allocate(order):
        @lru_cache(maxsize=None)
        def partition(day_index, offset):
            if day_index == len(days):
                return ((0, 0, 0, 0), ()) if offset == len(order) else None
            best = None
            for end in range(len(order), offset - 1, -1):
                current = calculate_day(day_index, order[offset:end])
                if current is None:
                    continue
                later = partition(day_index + 1, end)
                if later is None:
                    continue
                request = days[day_index][4]
                available = max(1, request.deadline_sod - request.depart_sod)
                occupied = current.finish_sod - request.depart_sod
                # 优先充分利用可用游览天数，再均衡每日行程负荷。
                # 通过平方利用率均衡驾车、等待与游览耗时，
                # 负荷相同时优先较低路程耗时与较早日期。
                daily_score = (
                    -int(bool(current.planned_node_ids)),
                    occupied * occupied * 86400 // (available * available),
                    current.total_drive_seconds,
                    day_index * len(current.planned_node_ids),
                )
                score = tuple(left + right for left, right in zip(daily_score, later[0]))
                if best is None or score < best[0]:
                    best = (score, (current, *later[1]))
            return best

        result = partition(0, 0)
        if result:
            allocation_scores[tuple(order)] = result[0]
        return result[1] if result else None

    def evaluate(request):
        order = tuple(request.order)
        unvisited = tuple(code for code in search_input.must_visit_ids if code not in order)
        schedule = allocate(order) if order and required.issubset(order) else None
        total = sum(day.cumulative_ticket_cents for day in schedule) if schedule else None
        budget_passed = total is not None and total <= request.budget_cents
        passed = bool(schedule) and budget_passed
        conflicts = ()
        if not schedule:
            conflicts = (Conflict("MULTIDAY_SCHEDULE_UNAVAILABLE", "当前顺序无法按日期完成游览和每天的到达要求。"),)
        elif not budget_passed:
            conflicts = (Conflict("BUDGET_EXCEEDED", "整趟行程的门票合计超出预算。"),)
        return CalcResult(
            request_id=request.request_id, mode=MODE_INITIAL, dataset_note="逐日核算的静态驾车估计",
            fully_calculable=bool(schedule), timeline_feasible=bool(schedule),
            future_hard_constraints_passed=bool(schedule), budget_passed=budget_passed,
            formally_passed=passed, return_only=False, return_only_eligible=False,
            planned_node_ids=order if schedule else (), must_visit_unmet_ids=unvisited,
            must_visit_satisfied_ids=tuple(code for code in order if code in required) if schedule else (),
            finish_sod=(len(days) - 1) * 86400 + schedule[-1].finish_sod if schedule else None,
            total_drive_seconds=sum(day.total_drive_seconds for day in schedule) if schedule else None,
            interest_score=sum(day.interest_score for day in schedule) if schedule else None,
            cumulative_ticket_cents=total, budget_cents=request.budget_cents,
            budget_overrun_cents=max(0, total - request.budget_cents) if total is not None else None,
            conflicts=conflicts, hard_violation_count=len(conflicts),
        )

    class Evaluator(RouteEvaluator):
        def _calculate_once(self, order):
            evaluation = super()._calculate_once(order)
            if evaluation.formally_passed:
                # 在保持可行性、兴趣匹配与景点数前提下，
                # 按与持久化行程一致的跨日均衡质量排序。
                evaluation = replace(evaluation, sort_key=(
                    *evaluation.sort_key[:3], *allocation_scores[tuple(order)], tuple(order),
                ))
            return evaluation

        def verify(self, order):
            calculate_day.cache_clear()
            return super().verify(order)

    return Evaluator(search_input, calculator=evaluate), allocate


def _build_plan(*, user, spec, origin, lodging, candidates):
    revision = CatalogState.current()
    prepared = _prepare_days(spec=spec, origin=origin, lodging=lodging, candidates=candidates)
    from .conflicts import planning_conflicts
    bookings = {}
    for day, codes in spec["reservations"].items():
        for code in codes:
            bookings.setdefault(code, []).append(str(day))
    conflicts = planning_conflicts(
        places=candidates, days=[(day, request.depart_sod, request.deadline_sod)
                                 for day, _, _, _, request, _ in prepared],
        required=spec["required"], bookings=bookings, budget_cents=spec["budget_cents"],
    )
    if conflicts:
        raise InvalidInput("\n".join(conflicts))
    missing_windows = {
        place.code for place in candidates
        if all(item[3].window_resolutions.get(place.code, {}).get("status") == "pending_source"
               for item in prepared)
    }
    blocking_windows = missing_windows.intersection(spec["required"])
    if len(missing_windows) == len(candidates):
        blocking_windows = missing_windows
    if blocking_windows:
        names = "、".join(place.name for place in candidates if place.code in blocking_windows)
        from catalog.validity import reference_needs_review
        expired = any(reference_needs_review(item[3].window_resolutions.get(code))
                      for code in blocking_windows for item in prepared)
        raise InvalidInput(
            f"{names}在 {spec['start_date']} 至 {spec['end_date']} 缺少已核实的开放时间资料，"
            + ("已超出核验参考期或缺少核验日期，请联系管理员重新核验资料。" if expired else "请改选已有适用资料的景点或调整游览日期。")
        )
    first = prepared[0][4]
    search_input = SearchInput(
        mode=MODE_INITIAL, date=first.date, origin_id=first.origin_id,
        depart_sod=first.depart_sod, deadline_sod=first.deadline_sod,
        budget_cents=first.budget_cents, interest_tags=first.interest_tags,
        reservation_ids=(), rest_intervals=(), nodes=first.nodes, legs=first.legs,
        searchable_ids=first.candidate_ids, must_visit_ids=tuple(spec["required"]),
        seed_routes=tuple(tuple(route) for route in spec.get("seed_routes", ())),
    )
    evaluator, allocate = _evaluator(prepared, search_input)
    result = Engine(search_input, SEARCH_PARAMS, seed=randbelow(2**31 - 1), evaluator=evaluator).run()
    if result.best is None or result.final_verification is None or not result.final_verification.formally_passed:
        raise InvalidInput("当前景点组合暂未找到符合日期、门票预算、开放时间和住宿往返要求的路线。可以减少必去景点、更换预约日期、延长每日时间或提高单人门票预算。")
    schedule = allocate(result.best.route)
    if CatalogState.current() != revision or any(item[3].catalog_revision != revision for item in prepared):
        raise CatalogUpdated("规划期间资料已更新，请重新生成跨日路线。")
    days = []
    for (day, departing, destination, snapshot, request, _), plan in zip(prepared, schedule):
        order = list(plan.planned_node_ids)
        days.append({
            "date": day.isoformat(),
            "origin_code": departing.code, "origin_name": departing.name,
            "destination_code": destination.code, "destination_name": destination.name,
            "depart_sod": request.depart_sod, "deadline_sod": request.deadline_sod,
            "order": order,
            "reservations": [code for code in request.confirmed_reservation_ids if code in order],
            "result": calc_adapter.result_to_dict(plan, [], [], window_resolutions=snapshot.window_resolutions),
        })
    return MultiDayPlan(
        owner=user, name=spec["name"], start_date=spec["start_date"], end_date=spec["end_date"],
        origin=origin, lodging=lodging, budget_cents=spec["budget_cents"], days=days,
        conditions={"interest_tags": spec["interest_tags"], "required": spec["required"],
                    "search_counts": result.counts, "stop_reason": result.stop_reason},
        catalog_revision=revision,
    )


def generate(*, user, spec, origin, lodging, candidates, request_key, commit=None):
    payload = {**spec, "origin": origin.code, "lodging": lodging.code,
               "candidates": [place.code for place in candidates]}
    observation = None
    started = None

    def prepare():
        nonlocal observation, started
        started = perf_counter()
        observation = management_metrics.start_multiday(owner=user, request_key=request_key, payload=payload)
        return _build_plan(user=user, spec=spec, origin=origin, lodging=lodging, candidates=candidates)

    def save_plan(plan):
        if CatalogState.current() != plan.catalog_revision:
            raise CatalogUpdated("规划期间资料已更新，请重新生成跨日路线。")
        plan.save()
        management_metrics.finish_multiday(*observation, plan=plan, duration_ms=round((perf_counter() - started) * 1000))
        return {"id": plan.pk}

    def save(plan):
        with commit(plan) if commit else nullcontext():
            return save_plan(plan)

    try:
        saved, _ = run_idempotent(
            owner=user, scope="multiday-generate", key=request_key, payload=payload,
            prepare=prepare, action=save,
        )
    except Exception as error:
        if observation is not None:
            management_metrics.finish_multiday(*observation, error=error, duration_ms=round((perf_counter() - started) * 1000))
        raise
    plan = MultiDayPlan.objects.filter(pk=saved["id"], owner=user).first()
    if plan is None:
        raise InvalidInput("这份路线已经删除，请刷新后重新规划。")
    return plan


@transaction.atomic
def adopt(*, user, plan):
    now = timezone.now()
    claimed = MultiDayPlan.objects.filter(pk=plan.pk, owner=user, adopted_at__isnull=True).update(adopted_at=now)
    if not claimed:
        return
    if CatalogState.current() != plan.catalog_revision:
        raise CatalogUpdated("资料已更新，请重新生成跨日路线。")
    total = sum(day["result"]["cumulative_ticket_cents"] for day in plan.days)
    spare, remainder = divmod(plan.budget_cents - total, len(plan.days))
    endpoints = {plan.origin.code: plan.origin, plan.lodging.code: plan.lodging}
    required = set(plan.conditions["required"])
    for index, day in enumerate(plan.days):
        trip = Trip.objects.create(
            owner=user, multiday=plan, name=f"{plan.name[:63]} · 第{index + 1}天",
            trip_date=day["date"], day_destination=endpoints[day["destination_code"]],
        )
        trip.refresh_from_db()
        services.confirm_conditions(
            user=user, trip=trip, expected_revision=trip.revision, data={
                "origin_code": day["origin_code"], "depart_sod": day["depart_sod"],
                "deadline_sod": day["deadline_sod"],
                "budget_cents": day["result"]["cumulative_ticket_cents"] + spare + int(index < remainder),
                "candidate_codes": day["order"], "must_visit_codes": [code for code in day["order"] if code in required],
                "interest_tags": plan.conditions["interest_tags"], "reservation_codes": day["reservations"],
            },
        )
        trip.refresh_from_db()
        preview = services.create_preview(trip=trip, expected_revision=trip.revision, order=day["order"])
        trip.refresh_from_db()
        services.adopt_preview(user=user, trip=trip, preview_id=preview.pk,
                               expected_revision=trip.revision, request_key=uuid4().hex)
    management_metrics.mark_multiday_adopted(plan)


@transaction.atomic
def delete(*, user, plan):
    # 检查子行程前先锁定行程组，避免采用与删除产生竞态。
    locked = MultiDayPlan.objects.filter(pk=plan.pk, owner=user).update(adopted_at=F("adopted_at"))
    if not locked:
        return
    trips = plan.daily_trips.all()
    if trips.filter(status=TripStatus.IN_PROGRESS).exists():
        raise StateNotAllowed("请先结束正在执行的当天路线，再删除这份行程。")
    for trip in trips:
        services.purge_trip(trip)
    plan.delete()
