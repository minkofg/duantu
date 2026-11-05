"""执行服务：开始、分步报告、纠错、结束。

关键点：
- 开始前检查公共资料更新与当前确认条件；有更新必须重新核算并采用，不能用一次通用确认复用旧结论。
- 开始成功即冻结当时使用的资料版本、路段版本与标签，之后后台更新不影响已开始行程。
- 普通报告只能补充尚无值的事实；改变已有事实必须走纠错并留前后值。
- 纠错先在内存里构造并校验完整新截面，通过后一次性保存目标、审计与修订。
- 活动状态来自“实际开始且未结束”，与是否填写预计离开无关。
"""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from catalog.models import CatalogState, Place
from planning.calc_adapter import dependency_problems, result_to_dict, run_calculation
from planning.errors import CatalogUpdated, InvalidInput, NotFoundOrForbidden, StateNotAllowed
from planning.idempotency import run_idempotent
from planning.models import Trip, TripStatus

from .models import Correction, RestFactKind, TripDeviation, TripPayment, TripRestFact, TripVisit, VisitResult

SOD_MAX = 86400
TRUE_TOKENS = {"1", "true", "on", "yes", "y"}
FALSE_TOKENS = {"0", "false", "off", "no", "n", ""}


def _opt_sod(value, label: str):
    if value in (None, ""):
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidInput(f"{label}必须是 0 到 86399 之间的整数秒。")
    if not 0 <= value < SOD_MAX:
        raise InvalidInput(f"{label}必须是 0 到 86399 之间的整数秒。")
    return value


def _strict_bool(raw, label: str) -> bool:
    """严格解析布尔：字符串 "0" 不能变成 True。"""

    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in TRUE_TOKENS:
        return True
    if text in FALSE_TOKENS:
        return False
    raise InvalidInput(f"{label}只能是是或否。")


# --------------------------------------------------------------------------- #
# 开始
# --------------------------------------------------------------------------- #


def start_trip(*, user, trip: Trip, expected_revision: int, request_key: str) -> tuple[dict, bool]:
    # 幂等载荷只标识意图；成功后重复提交直接返回原结果，不重复核算。
    payload = {"action": "start"}
    return run_idempotent(
        owner=user,
        scope=f"start:{trip.pk}",
        key=request_key,
        payload=payload,
        prepare=lambda: _prepare_start(trip=trip, expected_revision=expected_revision),
        action=lambda prepared: _do_start(prepared=prepared),
    )


def _prepare_start(*, trip: Trip, expected_revision: int) -> dict:
    """事务外准备：条件/状态/资料/启用检查 + 用当前统一核算入口完整复核。"""

    if trip.status != TripStatus.NOT_STARTED:
        raise StateNotAllowed("只有未开始的行程可以开始。")
    plan = trip.adopted_plan
    if plan is None:
        raise StateNotAllowed("尚未采用任何计划，不能开始。")
    condition = trip.current_condition
    if condition is None:
        raise StateNotAllowed("尚未确认条件，不能开始。")
    if plan.condition_version_id != condition.pk:
        raise StateNotAllowed(
            "当前确认条件与所采用的计划不是同一版本，请重新核算并采用后再开始。",
            plan_condition_version=plan.condition_version.version_no,
            current_condition_version=condition.version_no,
        )
    if condition.trip_date and condition.trip_date != trip.trip_date:
        raise StateNotAllowed(
            f"行程日期已改为 {trip.trip_date}，而当前条件基于 {condition.trip_date}；请重新确认条件与预约。"
        )

    problems = dependency_problems(
        trip=trip,
        used_versions=plan.used_versions,
        used_legs=plan.used_legs,
        mode=plan.mode,
        order=plan.order,
        origin_code=condition.origin.code,
    )
    if problems:
        raise CatalogUpdated(
            "开始前发现公共资料更新，请重新核算并采用新计划后再开始。",
            changed=problems,
            plan_catalog=plan.catalog_revision,
            current_catalog=CatalogState.current(),
        )

    # 开始时必须重验有效采用计划的完整核算（事务外计算）
    revision_at_start = CatalogState.current()
    result, snapshot, extra_conflicts = run_calculation(
        trip=trip, condition=condition, order=list(plan.order), mode=plan.mode
    )
    if snapshot.catalog_revision != revision_at_start:
        raise CatalogUpdated(
            "公共资料在复核过程中发生了变化，本次结论不可信，请重新核算。",
            before=revision_at_start,
            after=snapshot.catalog_revision,
        )
    payload = result_to_dict(result, extra_conflicts, snapshot.notes)
    if not payload["formally_passed"]:
        raise StateNotAllowed(
            "当前采用计划未通过完整核算，不能开始。",
            conflicts=[conflict["code"] for conflict in payload["conflicts"]],
        )
    return {
        "trip": trip,
        "plan": plan,
        "condition": condition,
        "snapshot": snapshot,
        "payload": payload,
        "trip_revision": expected_revision,
    }


def _do_start(*, prepared: dict) -> dict:
    plan = prepared["plan"]
    condition = prepared["condition"]
    snapshot = prepared["snapshot"]

    with transaction.atomic():
        trip = Trip.objects.get(pk=prepared["trip"].pk)
        trip.claim_write(prepared["trip_revision"])
        trip.refresh_from_db()
        if trip.status != TripStatus.NOT_STARTED:
            raise StateNotAllowed("行程状态已变化，不能重复开始。")
        if trip.multiday_id and Trip.objects.filter(multiday_id=trip.multiday_id, status=TripStatus.IN_PROGRESS).exclude(pk=trip.pk).exists():
            raise StateNotAllowed("请先结束同一趟行程中正在执行的那一天。")
        if trip.adopted_plan_id != plan.pk:
            raise StateNotAllowed("采用计划已变化，请重新检查后开始。")
        if trip.current_condition_id != condition.pk:
            raise StateNotAllowed("条件已变化，请重新核算并采用后再开始。")
        if CatalogState.current() != snapshot.catalog_revision:
            raise CatalogUpdated(
                "公共资料在核算之后发生了变化，开始已取消，请重新核算。",
                computed_catalog=snapshot.catalog_revision,
                current_catalog=CatalogState.current(),
            )
        problems = dependency_problems(
            trip=trip,
            used_versions=snapshot.used_versions,
            used_legs=snapshot.used_legs,
            mode=plan.mode,
            order=plan.order,
            origin_code=condition.origin.code,
        )
        if problems:
            raise CatalogUpdated("公共资料在核算之后发生了变化，开始已取消，请重新核算。", changed=problems)

        trip.frozen_versions = snapshot.used_versions
        trip.frozen_legs = snapshot.used_legs
        trip.frozen_tags = snapshot.used_tags
        trip.status = TripStatus.IN_PROGRESS
        trip.started_at = timezone.now()
        trip.reported_current_sod = condition.depart_sod
        trip.reported_location = condition.origin
        trip.save(
            update_fields=[
                "frozen_versions",
                "frozen_legs",
                "frozen_tags",
                "status",
                "started_at",
                "reported_current_sod",
                "reported_location",
                "updated_at",
            ]
        )
        trip.invalidate_previews("行程已开始，需基于执行状态重新核算。")
    return {"ok": True, "status": trip.status, "trip_revision": trip.revision, "plan_id": plan.pk}


# --------------------------------------------------------------------------- #
# 分步执行报告：只能补充尚无值的事实
# --------------------------------------------------------------------------- #


def report_facts(
    *,
    user,
    trip: Trip,
    expected_revision: int,
    request_key: str,
    data: dict,
    allow_reanchor_current: bool = False,
) -> tuple[dict, bool]:
    payload = {"action": "report", "data": _hashable(data)}
    return run_idempotent(
        owner=user,
        scope=f"report:{trip.pk}",
        key=request_key,
        payload=payload,
        action=lambda prepared: _do_report(
            trip=trip,
            expected_revision=expected_revision,
            data=data,
            allow_reanchor_current=allow_reanchor_current,
        ),
    )


def _hashable(data: dict) -> dict:
    return {key: ("" if value is None else value) for key, value in sorted(data.items())}


def _format_sod(sod: int) -> str:
    hours, rem = divmod(sod, 3600)
    minutes, seconds = divmod(rem, 60)
    if seconds:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{hours:02d}:{minutes:02d}"


def _latest_actual_sod(trip: Trip) -> int | None:
    stamps = []
    for visit in trip.visits.all():
        for value in (visit.arrive_sod, visit.visit_start_sod, visit.leave_sod):
            if value is not None:
                stamps.append(value)
    for rest in trip.rest_facts.all():
        if rest.end_sod is not None:
            stamps.append(rest.end_sod)
    return max(stamps) if stamps else None


def _do_report(
    *,
    trip: Trip,
    expected_revision: int,
    data: dict,
    allow_reanchor_current: bool = False,
) -> dict:
    current_sod = _opt_sod(data.get("current_sod"), "当前时刻")

    with transaction.atomic():
        trip.claim_write(expected_revision)
        trip.refresh_from_db()
        if trip.status != TripStatus.IN_PROGRESS:
            raise StateNotAllowed("只有执行中的行程可以报告实际进度。")

        if current_sod is not None:
            previous = trip.reported_current_sod
            if previous is not None and current_sod < previous:
                if not allow_reanchor_current:
                    raise InvalidInput(
                        f"当前时刻不能回退：已报告 {previous} 秒，本次为 {current_sod} 秒。"
                        "如需修正已确认的时刻，请使用纠错入口。"
                    )
                latest_actual = _latest_actual_sod(trip)
                if latest_actual is not None and current_sod < latest_actual:
                    raise InvalidInput(
                        f"当前时间不能早于已记录的实际游览或休息时刻（{_format_sod(latest_actual)}）。"
                    )
                trip.reported_current_sod = current_sod
            elif previous is None or current_sod > previous:
                trip.reported_current_sod = current_sod
        if data.get("current_location_code"):
            location = Place.objects.filter(code=data["current_location_code"]).first()
            if location is None:
                raise InvalidInput("当前地点不存在。")
            trip.reported_location = location

        place = None
        if data.get("place_code"):
            place = Place.objects.filter(code=data["place_code"], kind="attraction").first()
            if place is None:
                raise InvalidInput("实际记录只能指向景点；起点不能冒充已完成景点。")

        effective_now = trip.reported_current_sod
        needs_now = any(
            data.get(field) not in (None, "")
            for field in ("arrive_sod", "visit_start_sod", "leave_sod", "estimated_leave_sod", "rest_start_sod")
        )
        if needs_now and effective_now is None:
            raise InvalidInput("请先报告当前时刻，再报告实际到达、游览开始、离开或休息。")
        effective_now = effective_now if effective_now is not None else 0

        # A later actual position/time supersedes a departure forecast, never an actual visit.
        if not trip.current_activity_place_id and (current_sod is not None or data.get("current_location_code")):
            trip.estimated_leave_sod = None

        visit = None
        if place is not None:
            visit = TripVisit.objects.filter(trip=trip, place=place).first() or TripVisit(trip=trip, place=place)
            touched = False
            for field, label in (
                ("arrive_sod", "实际到达"),
                ("visit_start_sod", "实际游览开始"),
                ("leave_sod", "实际离开"),
            ):
                value = _opt_sod(data.get(field), label)
                if value is None:
                    continue
                existing = getattr(visit, field)
                if existing is not None and existing != value:
                    raise InvalidInput(
                        f"{label}已有记录（{existing} 秒），普通报告不能改写既有事实；请使用纠错入口。"
                    )
                if value > effective_now:
                    raise InvalidInput(f"{label}不能晚于当前时刻。")
                if existing is None:
                    setattr(visit, field, value)
                    touched = True
            if data.get("result"):
                result_value = str(data["result"])
                if result_value not in {VisitResult.COMPLETED, VisitResult.LEFT_EARLY}:
                    raise InvalidInput("游览结果只能是已完成游览或中途离开。")
                if visit.result is not None and visit.result != result_value:
                    raise InvalidInput("该景点的游览结果已有记录，普通报告不能改写；请使用纠错入口。")
                if visit.result is None:
                    visit.result = result_value
                    touched = True
            times = [t for t in (visit.arrive_sod, visit.visit_start_sod, visit.leave_sod) if t is not None]
            if times != sorted(times):
                raise InvalidInput("实际到达、实际游览开始、实际离开必须依次不晚于后一项。")
            if touched:
                visit.save()

        estimated = _opt_sod(data.get("estimated_leave_sod"), "预计离开")
        if estimated is not None:
            if place is None or visit is None or visit.visit_start_sod is None:
                raise InvalidInput("预计离开只能用于仍在游览的当前活动，请先报告该景点的游览开始。")
            if estimated < effective_now:
                raise InvalidInput("预计离开不能早于当前时刻。")
            trip.current_activity_place = place
            trip.estimated_leave_sod = estimated
        if visit is not None and (visit.leave_sod is not None or visit.result is not None):
            if trip.current_activity_place_id == place.pk:
                trip.current_activity_place = None
                trip.estimated_leave_sod = None
        elif visit is not None and place is not None and visit.visit_start_sod is not None:
            # 只允许一个真实进行中游览
            other = (
                trip.visits.exclude(pk=visit.pk)
                .filter(visit_start_sod__isnull=False, leave_sod__isnull=True, result__isnull=True)
                .first()
            )
            if other is not None and trip.current_activity_place_id != place.pk:
                raise InvalidInput(
                    f"{other.place.name} 仍在游览，请先报告它的实际离开或游览结果，再开始新的游览。"
                )
            # 活动状态来自“实际开始且未结束”，与是否填写预计离开无关
            trip.current_activity_place = place
            # 正在游览时人就在该景点：当前地点随之更新，避免出现“人在 A 却报位置在起点”
            trip.reported_location = place

        ready = _opt_sod(data.get("ready_sod"), "预计出发时间")
        if ready is not None:
            if trip.current_activity_place_id:
                raise InvalidInput("请填写当前游览的预计离开时间。")
            if ready < effective_now:
                raise InvalidInput("预计出发时间不能早于当前时间。")
            trip.estimated_leave_sod = ready

        if data.get("payment_unknown") or data.get("payment_cents") not in (None, ""):
            if place is None:
                raise InvalidInput("请指定门票对应的景点。")
            known = not bool(data.get("payment_unknown"))
            cents = data.get("payment_cents")
            if known:
                if isinstance(cents, bool) or not isinstance(cents, int) or cents < 0:
                    raise InvalidInput("已付门票金额必须是不小于 0 的整数分；金额未知请单独标记。")
            else:
                cents = None
            existing_payment = TripPayment.objects.filter(trip=trip, place=place).first()
            if existing_payment is not None:
                same = existing_payment.amount_known == known and existing_payment.amount_cents == cents
                if not same:
                    raise InvalidInput("该景点的已付门票已有记录，普通报告不能改写；请使用纠错入口。")
            else:
                TripPayment.objects.create(trip=trip, place=place, amount_cents=cents, amount_known=known)

        if data.get("rest_kind"):
            start = _opt_sod(data.get("rest_start_sod"), "休息开始")
            end = _opt_sod(data.get("rest_end_sod"), "休息结束")
            if start is None or end is None or start >= end:
                raise InvalidInput("休息事实需要合法的开始与结束时刻。")
            if end > effective_now:
                raise InvalidInput("已完成或已错过的休息必须是已经结束的事实。")
            kind = str(data["rest_kind"])
            if kind not in {RestFactKind.DONE, RestFactKind.MISSED}:
                raise InvalidInput("休息事实只能是已完成或已错过。")
            conflict = trip.rest_facts.filter(start_sod__lt=end, end_sod__gt=start).first()
            if conflict is not None:
                if conflict.start_sod == start and conflict.end_sod == end and conflict.kind == kind:
                    pass  # 同值重复：幂等，不重复写入
                elif conflict.start_sod == start and conflict.end_sod == end:
                    raise InvalidInput("该休息区间已有相反的事实记录，普通报告不能改写；请使用纠错入口。")
                else:
                    raise InvalidInput("该休息区间与已有休息事实重叠，不能重复登记。")
            else:
                TripRestFact.objects.create(
                    trip=trip,
                    start_sod=start,
                    end_sod=end,
                    kind=kind,
                    note=str(data.get("rest_note") or ""),
                )

        trip.save(
            update_fields=[
                "reported_current_sod",
                "reported_location",
                "current_activity_place",
                "estimated_leave_sod",
                "updated_at",
            ]
        )
        overspend = _record_overspend_deviation(trip)
        trip.invalidate_previews("执行事实已更新，旧预览失效。")

    return {"ok": True, "trip_revision": trip.revision, "overspend_cents": overspend}


def _record_overspend_deviation(trip: Trip) -> int | None:
    """已付金额超过当前预算时，把超支作为历史偏差留痕（不重复记账）。"""

    condition = trip.current_condition
    if condition is None:
        return None
    payments = list(trip.payments.all())
    if not payments or any(not payment.amount_known for payment in payments):
        return None
    total = sum(payment.amount_cents or 0 for payment in payments)
    overrun = total - condition.budget_cents
    if overrun <= 0:
        return None
    exists = trip.deviations.filter(kind="overspend", amount_cents=overrun).exists()
    if not exists:
        TripDeviation.objects.create(
            trip=trip,
            kind="overspend",
            detail=(
                f"在预算 {condition.budget_cents} 分的条件下已付 {total} 分，超支 {overrun} 分；"
                "该偏差保留，不因后续调整预算而消失。"
            ),
            amount_cents=overrun,
        )
    return overrun


# --------------------------------------------------------------------------- #
# 纠错：先校验完整新截面，再原子保存
# --------------------------------------------------------------------------- #


def correct_fact(*, user, trip: Trip, expected_revision: int, request_key: str, data: dict) -> tuple[dict, bool]:
    payload = {"action": "correct", "data": _hashable(data)}
    return run_idempotent(
        owner=user,
        scope=f"correct:{trip.pk}",
        key=request_key,
        payload=payload,
        action=lambda prepared: _do_correct(trip=trip, expected_revision=expected_revision, data=data),
    )


VISIT_FIELDS = {"arrive_sod", "visit_start_sod", "leave_sod", "result"}
PAYMENT_FIELDS = {"amount_cents", "amount_known"}
REST_FIELDS = {"start_sod", "end_sod", "kind"}


def _do_correct(*, trip: Trip, expected_revision: int, data: dict) -> dict:
    target = str(data.get("target") or "")
    target_id = data.get("target_id")
    field = str(data.get("field") or "")
    reason = str(data.get("reason") or "").strip()
    if not reason:
        raise InvalidInput("纠错必须填写说明，说明会随前后值一起保留。")

    with transaction.atomic():
        trip.claim_write(expected_revision)
        trip.refresh_from_db()
        if trip.status != TripStatus.IN_PROGRESS:
            raise StateNotAllowed("只有执行中的行程可以纠错。")

        if target == "visit":
            record = trip.visits.filter(pk=target_id).first()
            allowed = VISIT_FIELDS
        elif target == "payment":
            record = trip.payments.filter(pk=target_id).first()
            allowed = PAYMENT_FIELDS
        elif target == "rest":
            record = trip.rest_facts.filter(pk=target_id).first()
            allowed = REST_FIELDS
        else:
            raise InvalidInput("不支持的纠错目标。")
        if record is None:
            raise NotFoundOrForbidden("纠错目标不存在或不属于当前行程。")
        if field not in allowed:
            raise InvalidInput("该字段不允许纠错。")

        old_value = getattr(record, field)
        new_value = _coerce(field, data.get("new_value"))
        was_current = trip.current_activity_place_id == getattr(record, "place_id", None)
        # 先在内存里构造新状态并完整校验；不通过就不写任何东西
        _validate_proposed(trip, target, record, field, new_value)

        setattr(record, field, new_value)
        _apply_linked_fields(target, record, field)
        record.save()
        _sync_activity_state(trip, target, record, was_current)
        Correction.objects.create(
            trip=trip,
            target=target,
            target_id=record.pk,
            field=field,
            old_value="" if old_value is None else str(old_value),
            new_value="" if new_value is None else str(new_value),
            reason=reason,
            revision=trip.revision,
        )
        trip.save(update_fields=["current_activity_place", "estimated_leave_sod", "updated_at"])
        trip.invalidate_previews("纠错后需重新核算，旧预览不能采用。")
    return {"ok": True, "target": target, "field": field, "trip_revision": trip.revision}


def _validate_proposed(trip: Trip, target: str, record, field: str, new_value) -> None:
    """在内存里校验纠错后的完整截面：时序、当前时刻、活动状态、金额联动、休息互斥。"""

    current_sod = trip.reported_current_sod

    if target == "visit":
        values = {
            "arrive_sod": record.arrive_sod,
            "visit_start_sod": record.visit_start_sod,
            "leave_sod": record.leave_sod,
            "result": record.result,
        }
        values[field] = new_value
        times = [values[key] for key in ("arrive_sod", "visit_start_sod", "leave_sod") if values[key] is not None]
        if times != sorted(times):
            raise InvalidInput("纠错后的实际到达、游览开始、实际离开必须依次不晚于后一项。")
        if current_sod is not None:
            for key, label in (("arrive_sod", "实际到达"), ("visit_start_sod", "游览开始"), ("leave_sod", "实际离开")):
                value = values[key]
                if value is not None and value > current_sod:
                    raise InvalidInput(f"纠错后的{label}不能晚于已确认的当前时刻 {current_sod} 秒。")
        # 历史缺省时刻保持缺省：已经实际结束的历史游览可以只知道离开、不知道开始，
        # 只校验已知时刻的顺序与不晚于当前时刻，不凭空补齐。
        # 结果由本人明确确认，同样不要求先补齐历史开始/离开。
        in_progress = (
            values["visit_start_sod"] is not None
            and values["leave_sod"] is None
            and values["result"] is None
        )
        if in_progress:
            other = (
                trip.visits.exclude(pk=record.pk)
                .filter(visit_start_sod__isnull=False, leave_sod__isnull=True, result__isnull=True)
                .first()
            )
            if other is not None:
                raise InvalidInput(
                    f"{other.place.name} 仍在游览，不能通过纠错再开启第二个进行中的游览；"
                    "请先报告它的实际离开或游览结果。"
                )
            if trip.current_activity_place_id not in (None, record.place_id):
                raise InvalidInput("已有另一个景点处于进行中游览，不能把它改成当前活动。")
        return

    if target == "payment":
        known = record.amount_known
        cents = record.amount_cents
        if field == "amount_known":
            known = bool(new_value)
        if field == "amount_cents":
            cents = new_value
            known = cents is not None
        if known and (cents is None or cents < 0):
            raise InvalidInput("标记为已知金额时必须给出不小于 0 的整数分；金额未知请把状态改为未知。")
        if not known and cents is not None:
            raise InvalidInput("标记为金额未知时不能同时保留金额。")
        return

    if target == "rest":
        start = record.start_sod
        end = record.end_sod
        kind = record.kind
        if field == "start_sod":
            start = new_value
        if field == "end_sod":
            end = new_value
        if field == "kind":
            kind = new_value
        if start is None or end is None or start >= end:
            raise InvalidInput("纠错后的休息区间必须满足开始早于结束。")
        if current_sod is not None and end > current_sod:
            raise InvalidInput("纠错后的休息结束不能晚于已确认的当前时刻。")
        if kind not in {RestFactKind.DONE, RestFactKind.MISSED}:
            raise InvalidInput("休息事实只能是已完成或已错过。")
        for other in trip.rest_facts.exclude(pk=record.pk).filter(start_sod__lt=end, end_sod__gt=start):
            if other.kind != kind:
                raise InvalidInput("同一或重叠的休息区间不能既已完成又已错过。")
            raise InvalidInput("纠错后的休息区间与已有休息事实重叠。")
        return

    raise InvalidInput("不支持的纠错目标。")


def _apply_linked_fields(target: str, record, field: str) -> None:
    """金额已知/未知联动，避免出现「已知但金额为 NULL」这类非法组合。"""

    if target != "payment":
        return
    if field == "amount_cents":
        record.amount_known = record.amount_cents is not None
    elif field == "amount_known" and not record.amount_known:
        record.amount_cents = None


def _sync_activity_state(trip: Trip, target: str, record, was_current: bool) -> None:
    """纠错后同步派生状态：只允许一个进行中游览，且活动身份变化不继承旧预测。"""

    if target != "visit":
        return
    in_progress = record.visit_start_sod is not None and record.leave_sod is None and record.result is None
    if in_progress:
        trip.current_activity_place = record.place
        if not was_current:
            # 活动身份发生变化：旧的预计离开属于另一个活动，不能沿用
            trip.estimated_leave_sod = None
        return
    if was_current or trip.current_activity_place_id == record.place_id:
        trip.current_activity_place = None
        trip.estimated_leave_sod = None


def _coerce(field: str, raw):
    if field in {"arrive_sod", "visit_start_sod", "leave_sod", "start_sod", "end_sod"}:
        return _opt_sod(raw, "该时刻")
    if field == "result":
        if raw in (None, ""):
            return None
        value = str(raw)
        if value not in {VisitResult.COMPLETED, VisitResult.LEFT_EARLY}:
            raise InvalidInput("游览结果只能是已完成游览或中途离开。")
        return value
    if field == "kind":
        value = str(raw)
        if value not in {RestFactKind.DONE, RestFactKind.MISSED}:
            raise InvalidInput("休息事实只能是已完成或已错过。")
        return value
    if field == "amount_known":
        return _strict_bool(raw, "金额是否已知")
    if field == "amount_cents":
        if raw in (None, ""):
            return None
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            raise InvalidInput("金额必须是不小于 0 的整数分；金额未知请把状态改为未知。")
        return raw
    raise InvalidInput("不支持的字段。")


# --------------------------------------------------------------------------- #
# 结束
# --------------------------------------------------------------------------- #


def finish_trip(*, user, trip: Trip, expected_revision: int, request_key: str) -> tuple[dict, bool]:
    payload = {"action": "finish"}
    return run_idempotent(
        owner=user,
        scope=f"finish:{trip.pk}",
        key=request_key,
        payload=payload,
        action=lambda prepared: _do_finish(trip=trip, expected_revision=expected_revision),
    )


def _do_finish(*, trip: Trip, expected_revision: int) -> dict:
    with transaction.atomic():
        trip.claim_write(expected_revision)
        trip.refresh_from_db()
        if trip.status != TripStatus.IN_PROGRESS:
            raise StateNotAllowed("只有执行中的行程可以结束。")

        # 结束是用户的明确操作：这里只记录真实结束位置与状态，不替用户写“游览完成”或“已返程”
        target = trip.day_destination or (trip.current_condition.origin if trip.current_condition else None)
        origin_code = target.code if target else None
        location = trip.reported_location
        if trip.current_activity_place_id:
            place = trip.current_activity_place
            TripDeviation.objects.create(
                trip=trip,
                kind="early_termination",
                detail=(
                    f"结束行程时 {place.name}（{place.code}）仍在游览且未报告实际离开与游览结果；"
                    "该景点按未完成处理，不写成已完成。"
                ),
            )
        if location is not None and origin_code and location.code != origin_code:
            TripDeviation.objects.create(
                trip=trip,
                kind="finished_away_from_origin",
                detail=(
                    f"结束行程时实际位置为 {location.name}（{location.code}），"
                    + (f"尚未到达当天终点 {target.name}（{origin_code}）。" if trip.day_destination_id else
                       f"不是预设起点 {origin_code}；这里记录真实结束位置，不视为已经返回起点。")
                ),
            )

        trip.status = TripStatus.FINISHED
        trip.finished_at = timezone.now()
        trip.save(update_fields=["status", "finished_at", "updated_at"])
        trip.invalidate_previews("行程已结束，不能采用新计划。")
    return {"ok": True, "status": trip.status, "trip_revision": trip.revision}


def idempotent_result(*, user, trip: Trip, scope: str, key: str) -> dict:
    """幂等结果查询：同时绑定记录所有者与行程编号。"""

    from planning.models import IdempotencyRecord

    action, separator, trip_id = scope.partition(":")
    if trip.owner_id != user.pk or not action or not separator or trip_id != str(trip.pk):
        raise NotFoundOrForbidden("没有该请求标识的记录。")
    record = IdempotencyRecord.objects.filter(owner=user, scope=scope, key=key).first()
    if record is None:
        raise NotFoundOrForbidden("没有该请求标识的记录。")
    return {"scope": scope, "key": key, "payload_hash": record.payload_hash, "response": record.response_json}
