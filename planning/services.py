"""规划服务：条件确认、草稿顺序、核算预览、采用。

事务接缝（落实 P08）：
- 核算在事务外准备；写入时先用「带预期 revision 的条件更新」取得资格，
  再在**同一短事务内**复核状态、当前条件、执行截面、引用资料与当前启用状态；
- 采用/开始前的最后一步都会重新读一次 catalog revision，避免把校验之后、
  提交之前发生的资料更新漏过去（不使用 `select_for_update`）。
"""

from __future__ import annotations

from django.db import transaction

from catalog.models import CatalogState, Place
from catalog.presentation import dataset_public_note
from tripcalc import MODE_INITIAL, MODE_REMAINING

from .calc_adapter import (
    catalog_version_diff,
    dependency_problems,
    reservation_codes,
    rest_intervals,
    result_to_dict,
    run_calculation,
)
from .errors import CatalogUpdated, InvalidInput, NotFoundOrForbidden, PreviewInvalid, StaleRevision, StateNotAllowed
from .idempotency import run_idempotent
from .models import ConditionVersion, PlanKind, PlanMode, PlanVersion, Preview, Trip, TripStatus

SOD_MAX = 86400


def place_name_map() -> dict[str, str]:
    """只读展示用的「景点编码 → 名称」映射。

    - 覆盖**全部**景点（含已停用、含不可规划的待核实名录）：历史计划/历史公开版本里可能引用
      现在已经停用的编码，展示层仍应显示名称而不是编码；
    - 纯展示：不参与可规划状态、不参与候选筛选、不改变任何业务判断。
    """

    return {code: name for code, name in Place.objects.all().values_list("code", "name")}


def get_own_trip(user, trip_id) -> Trip:
    """所有私有入口统一按所有者取对象；不存在与无权限返回同一结果，不泄漏他人内容。"""

    trip = Trip.objects.filter(pk=trip_id, owner=user).first()
    if trip is None:
        raise NotFoundOrForbidden("行程不存在或不属于当前用户。")
    return trip


def get_own_preview(user, trip: Trip, preview_id) -> Preview:
    preview = trip.previews.filter(pk=preview_id).first()
    if preview is None:
        raise NotFoundOrForbidden("预览不存在或不属于当前行程。")
    return preview


def _sod(value, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidInput(f"{label}必须是 0 到 86399 之间的整数秒。")
    if not 0 <= value < SOD_MAX:
        raise InvalidInput(f"{label}必须是 0 到 86399 之间的整数秒。")
    return value


# --------------------------------------------------------------------------- #
# 条件：先给待确认卡，再确认生成新版本
# --------------------------------------------------------------------------- #


def _validate_trip_date(value) -> None:
    """行程日期必须是真实存在的日历日期。"""

    import datetime

    text = str(value)
    try:
        parsed = datetime.date.fromisoformat(text)
    except ValueError as exc:
        raise InvalidInput("行程日期必须是 YYYY-MM-DD 的真实日期。") from exc
    if parsed.year < 2000 or parsed.year > 2100:
        raise InvalidInput("行程日期必须在 2000 到 2100 年之间。")


def default_condition_input(*, trip: Trip) -> dict:
    """首次确认条件时的默认值：只用于「聊天里未提到的字段」，不代替用户确认。"""

    from catalog.presentation import default_planning_catalog

    catalog = default_planning_catalog()
    origin = catalog["origins"][0] if catalog and catalog.get("origins") else None
    if origin is None:
        origin = Place.objects.filter(
            kind="origin", is_enabled=True, planning_allowed=True
        ).order_by("code").first()
    if origin is None:
        raise InvalidInput("当前没有启用的预设起点，请先在后台维护资料。")
    return {
        "origin_code": origin.code,
        "depart_sod": 9 * 3600,
        "deadline_sod": 18 * 3600,
        "budget_cents": 0,
        "interest_tags": [],
        "rest_intervals": [],
        "rest_node_codes": [],
        "candidate_codes": [],
        "must_visit_codes": [],
        "reservation_codes": [],
    }


def validate_condition_date(trip: Trip, trip_date) -> None:
    if trip.multiday_id and trip_date is not None and str(trip_date) != str(trip.trip_date):
        raise InvalidInput("每日日期随跨日行程固定。")


def parse_condition_input(*, trip: Trip, data: dict, trip_date=None) -> dict:
    """校验并规范化一份待确认条件；不写库。`trip_date` 为本次要确认的日期（默认沿用行程日期）。"""

    from .dates import planning_date
    trip_date = planning_date(trip_date if trip_date is not None else trip.trip_date)
    validate_condition_date(trip, trip_date)
    origin_filter = {"kind": "origin"}
    if trip.multiday_id:
        parent = trip.multiday
        origin_filter = {"pk": parent.origin_id if trip.trip_date == parent.start_date else parent.lodging_id}
    origin = (
        Place.objects.filter(
            code=data.get("origin_code"),
            is_enabled=True,
            planning_allowed=True,
            **origin_filter,
        )
        .select_related("dataset")
        .first()
    )
    if origin is None:
        raise InvalidInput("请选择一个当前启用且可用于规划的预设起点。")
    if trip.current_condition is not None:
        previous_origin = trip.current_condition.origin
        if (
            previous_origin.dataset_id != origin.dataset_id
            or previous_origin.is_synthetic != origin.is_synthetic
        ):
            raise InvalidInput(
                "这份行程已按另一组资料确认；为避免混用交通路段，请新建行程切换真实资料或合成示例。"
            )

    depart_sod = _sod(data.get("depart_sod"), "出发时刻")
    deadline_sod = _sod(data.get("deadline_sod"), "返程截止")
    if depart_sod > deadline_sod:
        raise InvalidInput("出发时刻不得晚于返程截止时刻。")

    budget = data.get("budget_cents")
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
        raise InvalidInput("单人门票预算必须是不小于 0 的整数分。")

    candidate_codes = list(dict.fromkeys(str(code) for code in data.get("candidate_codes", [])))
    if trip.multiday_id and trip.current_condition_id:
        if not set(candidate_codes) <= set(trip.current_condition.candidate_codes):
            raise InvalidInput("当日调整只使用已经分配到这一天的景点。")
        if budget != trip.current_condition.budget_cents:
            raise InvalidInput("当日门票额度来自整趟行程的预算分配。")
    must_visit_codes = list(dict.fromkeys(str(code) for code in data.get("must_visit_codes", [])))
    if not set(must_visit_codes) <= set(candidate_codes):
        raise InvalidInput("必去景点必须来自候选清单，不能静默删除或放宽。")
    rest_node_codes = list(dict.fromkeys(str(code) for code in data.get("rest_node_codes", [])))
    if not set(rest_node_codes) <= set(candidate_codes) | {origin.code}:
        raise InvalidInput("固定休息地点只能选择本次候选景点或预设起点。")

    candidate_places = list(
        Place.objects.filter(code__in=candidate_codes).select_related("dataset")
    )
    known = {place.code for place in candidate_places}
    if set(candidate_codes) - known:
        raise InvalidInput("候选清单包含不存在的景点。")
    if any(
        place.dataset_id != origin.dataset_id or place.is_synthetic != origin.is_synthetic
        for place in candidate_places
    ):
        raise InvalidInput(
            "同一行程只能使用一个资料组的景点与道路。请按预设起点选择同组候选；"
            "其它资料组保留在全局候选清单，不会混入本行程。"
        )

    intervals = []
    for index, item in enumerate(data.get("rest_intervals", [])):
        start = _sod(item.get("start_sod"), f"第 {index + 1} 段休息开始")
        end = _sod(item.get("end_sod"), f"第 {index + 1} 段休息结束")
        if start >= end:
            raise InvalidInput(f"第 {index + 1} 段休息必须满足开始早于结束。")
        intervals.append([start, end, str(item.get("label") or "固定休息")])
    intervals.sort(key=lambda entry: (entry[0], entry[1]))
    for previous, current in zip(intervals, intervals[1:]):
        if current[0] < previous[1]:
            raise InvalidInput(
                f"固定休息区间不能重叠：[{previous[0]}-{previous[1]}] 与 [{current[0]}-{current[1]}]。"
            )
    if rest_node_codes and not intervals:
        raise InvalidInput("选择固定休息地点时，至少要填写一段固定休息时段。")

    effective_date = str(trip_date) if trip_date else str(trip.trip_date)
    statements = {
        "date": effective_date,
        "places": [str(code) for code in data.get("reservation_codes", [])],
    }
    if not set(statements["places"]) <= set(candidate_codes):
        raise InvalidInput("预约陈述只能针对本次候选清单中的景点。")

    return {
        "origin": origin,
        "depart_sod": depart_sod,
        "deadline_sod": deadline_sod,
        "budget_cents": budget,
        "interest_tags": [str(tag) for tag in data.get("interest_tags", [])],
        "rest_intervals": intervals,
        "rest_node_codes": rest_node_codes,
        "candidate_codes": candidate_codes,
        "must_visit_codes": must_visit_codes,
        "reservation_statements": statements,
    }


def _condition_rows(parsed: dict) -> list[dict]:
    return [
        {"label": "预设起点", "value": parsed["origin"].name},
        {"label": "出发时刻（当日秒）", "value": parsed["depart_sod"]},
        {"label": "返程截止（当日秒）", "value": parsed["deadline_sod"]},
        {"label": "单人门票预算（分）", "value": parsed["budget_cents"]},
        {"label": "候选景点", "value": "、".join(parsed["candidate_codes"])},
        {"label": "必去景点", "value": "、".join(parsed["must_visit_codes"]) or "无"},
        {"label": "兴趣标签", "value": "、".join(parsed["interest_tags"]) or "无"},
        {
            "label": "固定休息",
            "value": "；".join(f"{item[0]}-{item[1]}" for item in parsed["rest_intervals"]) or "无",
        },
        {"label": "固定休息地点", "value": "、".join(parsed["rest_node_codes"]) or "自动选择资料明确允许地点"},
        {"label": "预约日期", "value": parsed["reservation_statements"]["date"]},
        {"label": "预约景点", "value": "、".join(parsed["reservation_statements"]["places"]) or "无"},
    ]


def _current_rows(condition: ConditionVersion | None) -> list[dict]:
    if condition is None:
        return []
    return [
        {"label": "预设起点", "value": condition.origin.name},
        {"label": "出发时刻（当日秒）", "value": condition.depart_sod},
        {"label": "返程截止（当日秒）", "value": condition.deadline_sod},
        {"label": "单人门票预算（分）", "value": condition.budget_cents},
        {"label": "候选景点", "value": "、".join(condition.candidate_codes)},
        {"label": "必去景点", "value": "、".join(condition.must_visit_codes) or "无"},
        {"label": "兴趣标签", "value": "、".join(condition.interest_tags) or "无"},
        {
            "label": "固定休息",
            "value": "；".join(f"{item[0]}-{item[1]}" for item in condition.rest_intervals) or "无",
        },
        {"label": "固定休息地点", "value": "、".join(condition.rest_node_codes or []) or "自动选择资料明确允许地点"},
        {"label": "预约日期", "value": condition.reservation_date},
        {"label": "预约景点", "value": "、".join(condition.reserved_codes) or "无"},
    ]


def pending_condition_diff(*, trip: Trip, parsed: dict) -> list[dict]:
    """待确认卡：把将要写入的新值与当前条件逐项对照，供本人在提交前确认。"""

    current = {row["label"]: row["value"] for row in _current_rows(trip.current_condition)}
    rows = []
    for row in _condition_rows(parsed):
        before = current.get(row["label"], "（尚无确认条件）")
        rows.append({"label": row["label"], "before": before, "after": row["value"], "changed": before != row["value"]})
    return rows


def confirm_conditions(
    *, user, trip: Trip, expected_revision: int, data: dict, trip_date=None
) -> ConditionVersion:
    """显式确认后形成不可变条件版本；未确认不写成已确认。

    `trip_date` 非空且与当前行程日期不同时，在同一事务内原子更新行程日期，
    新条件版本与预约陈述都按新日期建立（执行中行程的预约由调用方先按规则处理）。
    """

    parsed = parse_condition_input(trip=trip, data=data, trip_date=trip_date)

    with transaction.atomic():
        trip.claim_write(expected_revision)
        trip.refresh_from_db()
        validate_condition_date(trip, trip_date)
        if trip.status == TripStatus.FINISHED:
            raise StateNotAllowed("已结束行程不能修改条件。")
        if trip_date is not None and str(trip_date) != str(trip.trip_date):
            # 与既有基础信息表单一致：执行中/已结束的行程不能改日期，AI 确认也不能绕过
            if trip.status != TripStatus.NOT_STARTED:
                raise StateNotAllowed("执行中或已结束的行程不能修改行程日期；如需改期请新建行程。")
            _validate_trip_date(trip_date)
            trip.trip_date = trip_date
            trip.save(update_fields=["trip_date", "updated_at"])
            trip.refresh_from_db()
        condition = ConditionVersion.objects.create(
            trip=trip,
            version_no=trip.next_condition_version_no(),
            trip_date=trip.trip_date,
            origin=parsed["origin"],
            depart_sod=parsed["depart_sod"],
            deadline_sod=parsed["deadline_sod"],
            budget_cents=parsed["budget_cents"],
            interest_tags=parsed["interest_tags"],
            rest_intervals=parsed["rest_intervals"],
            rest_node_codes=parsed["rest_node_codes"],
            candidate_codes=parsed["candidate_codes"],
            must_visit_codes=parsed["must_visit_codes"],
            reservation_statements=parsed["reservation_statements"],
        )
        trip.current_condition = condition
        trip.save(update_fields=["current_condition", "updated_at"])
        trip.invalidate_previews("条件已更新，旧预览失效。")
    return condition


def update_trip_basics(*, trip: Trip, expected_revision: int, name: str, trip_date) -> None:
    """本人未开始草稿的名称/日期编辑；日期改变后必须重新确认条件与预约。"""

    if trip.status != TripStatus.NOT_STARTED:
        raise StateNotAllowed("执行中或已结束的行程不能修改名称与日期。")
    clean_name = str(name or "").strip()
    if not clean_name:
        raise InvalidInput("行程名称不能为空。")
    if trip_date is None:
        raise InvalidInput("请填写合法的行程日期（YYYY-MM-DD）。")

    with transaction.atomic():
        trip.claim_write(expected_revision)
        trip.refresh_from_db()
        if trip.status != TripStatus.NOT_STARTED:
            raise StateNotAllowed("执行中或已结束的行程不能修改名称与日期。")
        date_changed = trip.trip_date != trip_date
        validate_condition_date(trip, trip_date)
        trip.name = clean_name
        trip.trip_date = trip_date
        trip.save(update_fields=["name", "trip_date", "updated_at"])
        if date_changed:
            trip.invalidate_previews("行程日期已改，旧预览失效。")


# --------------------------------------------------------------------------- #
# 草稿顺序
# --------------------------------------------------------------------------- #


def save_draft_order(*, trip: Trip, expected_revision: int, order: list[str], mode: str | None = None) -> PlanVersion:
    """手工编排：保存草稿顺序，允许未核算或未通过。"""

    condition = trip.current_condition
    if condition is None:
        raise InvalidInput("请先确认条件，再编排顺序。")

    codes = [str(code) for code in order]
    if len(set(codes)) != len(codes):
        raise InvalidInput("顺序中不能出现重复景点。")
    if not set(codes) <= set(condition.candidate_codes):
        raise InvalidInput("顺序只能包含本次确认的候选景点。")

    with transaction.atomic():
        trip.claim_write(expected_revision)
        trip.refresh_from_db()
        if trip.status == TripStatus.FINISHED:
            raise StateNotAllowed("已结束行程不能修改顺序。")
        plan = PlanVersion.objects.create(
            trip=trip,
            version_no=trip.next_plan_version_no(),
            mode=mode or (MODE_REMAINING if trip.status == TripStatus.IN_PROGRESS else MODE_INITIAL),
            kind=PlanKind.DRAFT,
            condition_version=condition,
            order=codes,
            used_versions={},
            used_legs={},
            catalog_revision=CatalogState.current(),
            result_snapshot={},
        )
        trip.invalidate_previews("草稿顺序已更新，旧预览失效。")
    return plan


# --------------------------------------------------------------------------- #
# 核算预览
# --------------------------------------------------------------------------- #


def create_preview(*, trip: Trip, expected_revision: int, order: list[str],
                   request_key: str | None = None, adjustment: dict | None = None) -> Preview:
    """核算并生成预览；预览不覆盖当前采用计划。"""

    def prepare():
        # 核算仍在事务外；执行页重投可以直接返回已生成的预览。
        calculation_trip = trip
        codes = [str(code) for code in order]
        position = None
        if adjustment is not None:
            from execution.adjustment import prepare_adjustment, projected_trip

            trip.refresh_from_db()
            if trip.revision != expected_revision:
                raise StaleRevision("行程已更新，请基于最新进度重新调整。")
            codes, position = prepare_adjustment(trip, adjustment)
            calculation_trip = projected_trip(trip, position)
        condition = trip.current_condition
        if condition is None:
            raise InvalidInput("请先确认条件。")
        if len(set(codes)) != len(codes):
            raise InvalidInput("顺序中不能出现重复景点。")
        if not set(codes) <= set(condition.candidate_codes):
            raise InvalidInput("顺序只能包含本次确认的候选景点。")
        in_progress = trip.status == TripStatus.IN_PROGRESS
        mode = MODE_REMAINING if in_progress else MODE_INITIAL
        result, snapshot, extra_conflicts = run_calculation(
            trip=calculation_trip,
            condition=condition,
            order=codes,
            mode=mode,
            extra_places=[calculation_trip.reported_location] if calculation_trip.reported_location_id else [],
            frozen_versions=trip.frozen_versions if in_progress else None,
            frozen_legs=trip.frozen_legs if in_progress else None,
            frozen_tags=trip.frozen_tags if in_progress else None,
        )
        payload = result_to_dict(
            result,
            extra_conflicts,
            snapshot.notes,
            window_resolutions=snapshot.window_resolutions,
            dataset_note=dataset_public_note(condition.origin.dataset),
        )

        if position is not None:
            payload["adjustment_position"] = position
        return condition, codes, mode, snapshot, payload

    def save(prepared):
        condition, codes, mode, snapshot, payload = prepared
        expected_status = TripStatus.IN_PROGRESS if mode == MODE_REMAINING else TripStatus.NOT_STARTED
        with transaction.atomic():
            revision = expected_revision
            if adjustment is None:
                trip.claim_write(expected_revision)
                revision = trip.revision
            # 对调整请求先写预览行，取得 SQLite 写锁后再锁/读行程修订号。
            preview = Preview.objects.create(
                trip=trip,
                condition_version=condition,
                mode=mode,
                order=codes,
                trip_revision=revision,
                catalog_revision=snapshot.catalog_revision,
                used_versions=snapshot.used_versions,
                used_legs=snapshot.used_legs,
                result_snapshot=payload,
                is_valid=True,
            )
            if adjustment is not None:
                locked = Trip.objects.select_for_update().get(pk=trip.pk)
                trip.revision = locked.revision
                trip.current_condition_id = locked.current_condition_id
                trip.status = locked.status
            else:
                trip.refresh_from_db()
            if trip.revision != preview.trip_revision:
                raise StaleRevision("行程已更新，请基于最新进度重新核算。")
            if trip.current_condition_id != condition.pk:
                raise StateNotAllowed("条件已变更，请基于最新条件重新核算。")
            if trip.status != expected_status:
                raise StateNotAllowed("行程状态已变化，请重新核算。")
            if CatalogState.current() != snapshot.catalog_revision:
                raise CatalogUpdated(
                    "公共资料在核算过程中发生了变化，本次预览不可信，请重新核算。",
                    preview_catalog=snapshot.catalog_revision,
                    current_catalog=CatalogState.current(),
                )
            trip.previews.filter(is_valid=True).exclude(pk=preview.pk).update(
                is_valid=False, invalid_reason="已有更新的预览",
            )
        return {"preview_id": preview.pk}

    if request_key:
        scope = "execution-adjustment" if adjustment is not None else "execution-preview"
        intent = ({"adjustment": adjustment} if adjustment is not None else
                  {"order": [str(code) for code in order], "revision": expected_revision})
        response, _ = run_idempotent(
            owner=trip.owner, scope=f"{scope}:{trip.pk}", key=request_key,
            payload=intent, prepare=prepare, action=save,
        )
    else:
        response = save(prepare())
    return Preview.objects.get(pk=response["preview_id"], trip=trip)


# --------------------------------------------------------------------------- #
# 采用
# --------------------------------------------------------------------------- #


def adopt_preview(*, user, trip: Trip, preview_id, expected_revision: int, request_key: str) -> tuple[dict, bool]:
    """采用预览：带幂等标识；同 key 同载荷重复直接返回原成功，不重复核算。"""

    # 幂等载荷只标识“意图”（采用哪个预览），不含 expected_revision：
    # 采用成功后同一请求重复提交应返回原成功，即使 revision 已经变化。
    payload = {"action": "adopt", "preview_id": int(preview_id)}
    return run_idempotent(
        owner=user,
        scope=f"adopt:{trip.pk}",
        key=request_key,
        payload=payload,
        prepare=lambda: _prepare_adoption(
            trip=trip, preview_id=preview_id, expected_revision=expected_revision
        ),
        action=lambda prepared: _do_adopt(prepared=prepared),
    )


def _prepare_adoption(*, trip: Trip, preview_id, expected_revision: int) -> dict:
    """事务外准备：用**当前统一核算入口**对这次采用完整复核一遍。

    不能只信预览里存的旧布尔；结论必须在当前条件、当前执行截面、
    冻结/最新资料与当前启用状态下重新得出。
    """

    preview = get_own_preview(trip.owner, trip, preview_id)
    revision_at_start = CatalogState.current()
    _ensure_preview_usable(trip, preview, expected_revision)
    return _verify_adoption(trip=trip, preview=preview, condition=trip.current_condition,
                            revision_at_start=revision_at_start)


def _verify_adoption(*, trip, preview, condition, revision_at_start=None) -> dict:
    if revision_at_start is None:
        revision_at_start = CatalogState.current()
    in_progress = trip.status == TripStatus.IN_PROGRESS
    order = list(preview.order)
    position = preview.result_snapshot.get("adjustment_position")
    calculation_trip = trip
    if position is not None:
        from execution.adjustment import projected_trip

        calculation_trip = projected_trip(trip, position)
    result, snapshot, extra_conflicts = run_calculation(
        trip=calculation_trip,
        condition=condition,
        order=order,
        mode=preview.mode,
        extra_places=[calculation_trip.reported_location] if position is not None else [],
        frozen_versions=trip.frozen_versions if in_progress else None,
        frozen_legs=trip.frozen_legs if in_progress else None,
        frozen_tags=trip.frozen_tags if in_progress else None,
    )
    if snapshot.catalog_revision != revision_at_start:
        raise CatalogUpdated(
            "公共资料在复核过程中发生了变化，本次结论不可信，请重新核算。",
            before=revision_at_start,
            after=snapshot.catalog_revision,
        )
    problems = dependency_problems(
        trip=trip,
        used_versions=snapshot.used_versions,
        used_legs=snapshot.used_legs,
        mode=preview.mode,
        order=order,
        origin_code=condition.origin.code,
    )
    if problems:
        raise CatalogUpdated(
            "本次复核发现公共资料已变化（含停用或版本更新），请重新核算后再采用。",
            changed=problems,
            computed_catalog=snapshot.catalog_revision,
            current_catalog=CatalogState.current(),
        )
    payload = result_to_dict(
        result,
        extra_conflicts,
        snapshot.notes,
        window_resolutions=snapshot.window_resolutions,
        dataset_note=dataset_public_note(condition.origin.dataset),
    )
    if not payload["formally_passed"]:
        raise PreviewInvalid(
            "当前统一核算未通过，不能采用这份预览。",
            conflicts=[conflict["code"] for conflict in payload["conflicts"]],
        )
    return {
        "preview": preview,
        "condition": condition,
        "order": order,
        "snapshot": snapshot,
        "payload": payload,
        "trip_revision": trip.revision,
        "adjustment_position": position,
    }


def _do_adopt(*, prepared: dict) -> dict:
    preview = prepared["preview"]
    condition = prepared["condition"]
    snapshot = prepared["snapshot"]
    expected_revision = prepared["trip_revision"]

    with transaction.atomic():
        trip = Trip.objects.get(pk=preview.trip_id)
        trip.claim_write(expected_revision)
        trip.refresh_from_db()
        if trip.status == TripStatus.FINISHED:
            raise StateNotAllowed("已结束行程不能采用新计划。")
        # CAS 取得写资格后，逐项比较这次核算所绑定的依据是否还是同一份
        if trip.current_condition_id != condition.pk:
            raise StateNotAllowed("条件已变化，请重新核算并采用。")
        position = prepared.get("adjustment_position")
        if preview.pk is not None:
            locked_preview = Preview.objects.select_for_update().only("is_valid", "invalid_reason").get(pk=preview.pk)
            preview.is_valid = locked_preview.is_valid
            preview.invalid_reason = locked_preview.invalid_reason
            if not preview.is_valid:
                raise PreviewInvalid(preview.invalid_reason or "该预览已失效，不能采用。")
        problems = dependency_problems(
            trip=trip,
            used_versions=snapshot.used_versions,
            used_legs=snapshot.used_legs,
            mode=preview.mode,
            order=prepared["order"],
            origin_code=condition.origin.code,
        )
        if problems:
            raise CatalogUpdated(
                "本次核算依据的公共资料已变化，采用已取消，请重新核算。",
                changed=problems,
                computed_catalog=snapshot.catalog_revision,
                current_catalog=CatalogState.current(),
            )
        if CatalogState.current() != snapshot.catalog_revision:
            raise CatalogUpdated(
                "公共资料在校验之后发生了变化，采用已取消，请重新核算。",
                computed_catalog=snapshot.catalog_revision,
                current_catalog=CatalogState.current(),
            )
        plan = PlanVersion.objects.create(
            trip=trip,
            version_no=trip.next_plan_version_no(),
            mode=preview.mode,
            kind=PlanKind.ADOPTED,
            condition_version=condition,
            order=prepared["order"],
            used_versions=snapshot.used_versions,
            used_legs=snapshot.used_legs,
            catalog_revision=snapshot.catalog_revision,
            # 保存**本次实际复核**的结论，而不是预览里的旧结论
            result_snapshot=prepared["payload"],
        )
        trip.adopted_plan = plan
        fields = ["adopted_plan", "updated_at"]
        if position is not None:
            for field, value in position.items():
                setattr(trip, field, value)
            fields.extend(position)
        trip.save(update_fields=fields)
        trip.invalidate_previews("已被新的采用替代")
    return {
        "ok": True,
        "plan_id": plan.pk,
        "plan_version_no": plan.version_no,
        "trip_revision": trip.revision,
    }


def _ensure_preview_usable(trip: Trip, preview: Preview, expected_revision: int) -> None:
    """采用前的完整复核：所有者、状态、revision、条件、资料依据与核算结论。"""

    if not preview.is_valid:
        raise PreviewInvalid(preview.invalid_reason or "该预览已失效，不能采用。")
    if preview.trip_revision != expected_revision or trip.revision != expected_revision:
        raise PreviewInvalid(
            "预览基于更早的行程状态，页面已过期，不能采用。",
            preview_revision=preview.trip_revision,
            expected=expected_revision,
        )
    if preview.condition_version_id != trip.current_condition_id:
        raise PreviewInvalid("条件已变更，该预览已失效，不能采用。")
    problems = dependency_problems(
        trip=trip,
        used_versions=preview.used_versions,
        used_legs=preview.used_legs,
        mode=preview.mode,
        order=preview.order,
        origin_code=preview.condition_version.origin.code,
    )
    if problems:
        raise CatalogUpdated(
            "本次预览依据的公共资料已变化，需重新核算并采用后再开始。",
            changed=problems,
            preview_catalog=preview.catalog_revision,
            current_catalog=CatalogState.current(),
        )
    if not (preview.result_snapshot or {}).get("formally_passed"):
        raise PreviewInvalid("该预览未通过完整核算，不能采用。")


# --------------------------------------------------------------------------- #
# 比较与资料差异
# --------------------------------------------------------------------------- #


def compare_preview(trip: Trip, preview: Preview) -> dict:
    """比较预览与当前采用计划：增删景点、顺序、时间与费用差异。"""

    adopted = trip.adopted_plan
    before_order = list(adopted.order) if adopted is not None else []
    after_order = list(preview.order)
    before_result = (adopted.result_snapshot or {}) if adopted is not None else {}
    after_result = preview.result_snapshot or {}

    return {
        "has_adopted": adopted is not None,
        "adopted_version_no": adopted.version_no if adopted is not None else None,
        "before_order": before_order,
        "after_order": after_order,
        "added": [code for code in after_order if code not in before_order],
        "removed": [code for code in before_order if code not in after_order],
        "order_changed": before_order != after_order,
        "before_finish_sod": before_result.get("finish_sod"),
        "after_finish_sod": after_result.get("finish_sod"),
        "before_ticket_cents": before_result.get("cumulative_ticket_cents"),
        "after_ticket_cents": after_result.get("cumulative_ticket_cents"),
        "before_budget_cents": before_result.get("budget_cents"),
        "after_budget_cents": after_result.get("budget_cents"),
        "before_formally_passed": before_result.get("formally_passed"),
        "after_formally_passed": after_result.get("formally_passed"),
    }


def live_remaining(trip: Trip) -> dict | None:
    """执行中行程的当前剩余核算（只读，不落库）。"""

    if trip.status != TripStatus.IN_PROGRESS or trip.current_condition is None:
        return None
    condition = trip.current_condition
    order = pending_order(trip)
    extra = [trip.reported_location] if trip.reported_location_id else []
    result, snapshot, extra_conflicts = run_calculation(
        trip=trip,
        condition=condition,
        order=order,
        mode=MODE_REMAINING,
        extra_places=extra,
        frozen_versions=trip.frozen_versions,
        frozen_legs=trip.frozen_legs,
        frozen_tags=trip.frozen_tags,
    )
    return result_to_dict(
        result,
        extra_conflicts,
        snapshot.notes,
        window_resolutions=snapshot.window_resolutions,
        dataset_note=dataset_public_note(condition.origin.dataset),
    )


def pending_order(trip: Trip) -> list[str]:
    """执行中的待执行顺序：从采用的计划里剔除已访问景点。"""

    adopted = trip.adopted_plan
    if adopted is None:
        return []
    visited = set(trip.visits.values_list("place__code", flat=True))
    return [code for code in adopted.order if code not in visited]


def current_plan_status(trip: Trip) -> dict:
    """当前采用计划的**当前**有效性：条件/资料/日期 + 实际执行与预算。

    执行中按冻结依据判断资料，不因全局 catalog revision 变化就要求换新价。
    """

    status = dict(trip.plan_status())
    if not status["has_plan"]:
        return status

    plan = trip.adopted_plan
    if trip.status == TripStatus.IN_PROGRESS:
        problems = dependency_problems(
            trip=trip,
            used_versions=plan.used_versions,
            used_legs=plan.used_legs,
            mode=plan.mode,
            order=plan.order,
            origin_code=plan.condition_version.origin.code,
        )
        status["catalog_stale"] = bool(problems)
        status["dependency_notes"] = problems
        status["execution_updated"] = bool(
            plan.created_at and trip.updated_at and trip.updated_at > plan.created_at
        )
        live = live_remaining(trip)
        status["live_result"] = live
        status["current_formally_passed"] = bool(live and live.get("formally_passed"))
        status["current_budget_passed"] = bool(live and live.get("budget_passed"))
    else:
        status["execution_updated"] = False
        status["current_formally_passed"] = bool((plan.result_snapshot or {}).get("formally_passed"))
        status["current_budget_passed"] = bool((plan.result_snapshot or {}).get("budget_passed"))
    return status


def catalog_diff_for_plan(trip: Trip) -> list[dict]:
    """开始前资料差异：把已采用计划所用资料与当前资料逐字段对照。"""

    plan = trip.adopted_plan
    if plan is None:
        return []
    return catalog_version_diff(plan.used_versions, plan.used_legs)


def dependency_notes(trip: Trip) -> list[str]:
    plan = trip.adopted_plan
    if plan is None:
        return []
    return dependency_problems(
        trip=trip,
        used_versions=plan.used_versions,
        used_legs=plan.used_legs,
        mode=plan.mode,
        order=plan.order,
        origin_code=plan.condition_version.origin.code,
    )


def condition_diff(current: ConditionVersion, previous: ConditionVersion | None) -> list[dict]:
    """条件确认卡展示的本次字段与旧值差异（已写入后的历史对照）。"""

    if previous is None:
        return []
    before = {row["label"]: row["value"] for row in _current_rows(previous)}
    return [
        {"label": row["label"], "before": before.get(row["label"], "—"), "after": row["value"], "changed": True}
        for row in _current_rows(current)
        if before.get(row["label"], "—") != row["value"]
    ]


# --------------------------------------------------------------------------- #
# 行程操作
# --------------------------------------------------------------------------- #


def purge_trip(trip: Trip) -> None:
    """按依赖顺序拆除一份行程的全部记录。

    搜索运行对条件/计划版本是 PROTECT，计划/预览对条件版本也是 PROTECT，
    Trip 与条件/计划之间又是环形引用，因此必须显式按序拆除。
    """

    # AI 批次/条件建议对条件版本是 PROTECT，必须先拆；预算账项是审计记录，不随行程删除
    trip.condition_patches.all().delete()
    trip.ai_batches.all().delete()
    trip.search_runs.all().delete()
    trip.previews.all().delete()
    trip.plans.all().delete()
    Trip.objects.filter(pk=trip.pk).update(current_condition=None, adopted_plan=None)
    trip.conditions.all().delete()
    trip.delete()


def delete_trip(*, trip: Trip, expected_revision: int) -> None:
    if trip.multiday_id:
        raise StateNotAllowed("这一天属于一份跨日行程。")
    with transaction.atomic():
        trip.claim_write(expected_revision)
        trip.refresh_from_db()
        if trip.status not in {TripStatus.NOT_STARTED, TripStatus.FINISHED}:
            raise StateNotAllowed("请先结束正在进行的行程，再删除。")
        # 活跃公开副本存在时拒绝删除；撤回/删除公开内容后可再删（不影响他人已复制的草稿）
        from sharing.models import PublicStatus
        if trip.public_routes.filter(status=PublicStatus.PUBLISHED).exists():
            raise StateNotAllowed("该行程还有发布中的公开副本，请先撤回或删除公开内容再删除行程。")
        purge_trip(trip)


__all__ = [
    "get_own_trip",
    "place_name_map",
    "get_own_preview",
    "parse_condition_input",
    "pending_condition_diff",
    "confirm_conditions",
    "update_trip_basics",
    "save_draft_order",
    "create_preview",
    "adopt_preview",
    "compare_preview",
    "catalog_diff_for_plan",
    "dependency_notes",
    "condition_diff",
    "purge_trip",
    "delete_trip",
    "rest_intervals",
    "reservation_codes",
    "PlanMode",
]
