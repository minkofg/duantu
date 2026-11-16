"""单一适配层：把数据库快照转成 `tripcalc` 的显式输入。

业务入口（预览、采用、开始、剩余规划）都只经这里调用 `tripcalc.calculate`，
不另写一套核算规则。执行中的行程使用开始时冻结的资料版本、路段版本与标签。

适配层还负责两类**属于本系统**的阻断项（T1 不感知行程状态）：
仍在游览但没有预计离开时间、预约陈述绑定的是别的日期。它们会写入结果快照，
使 `formally_passed` 为假，而不是让方案悄悄通过。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from catalog.models import CatalogState, Place, PlaceVersion, TransportLeg
from tripcalc import (
    CalcRequest,
    CalcResult,
    CurrentActivity,
    Duration,
    ExecutionSnapshot,
    HistoryDeviation,
    Interval,
    LegSnapshot,
    MODE_INITIAL,
    MODE_REMAINING,
    Money,
    NodeSnapshot,
    Payment,
    ValueStatus,
    VisitRecord,
    calculate,
)

REST_LABEL_DEFAULT = "固定休息"
IN_PROGRESS = "in_progress"


@dataclass(frozen=True)
class CalcSnapshot:
    nodes: tuple[NodeSnapshot, ...]
    legs: tuple[LegSnapshot, ...]
    used_versions: dict
    used_legs: dict
    used_tags: dict
    catalog_revision: int
    notes: tuple[str, ...]
    window_resolutions: dict[str, dict] = field(default_factory=dict)


def _status(value: str) -> ValueStatus:
    try:
        return ValueStatus(value)
    except ValueError:
        return ValueStatus.UNKNOWN


def _window_problems(version: PlaceVersion) -> list[str]:
    """资料结构校验：不合法资料必须显式报错，不能 500，也不能静默过滤后当完整数据。"""

    problems: list[str] = []
    if version.ticket_status == "known" and version.ticket_cents is None:
        problems.append("票价为已知但没有数值")
    if version.ticket_cents is not None and version.ticket_cents < 0:
        problems.append("票价为负数")
    if version.duration_status == "known" and version.visit_duration_seconds is None:
        problems.append("游览时长为已知但没有数值")
    if version.visit_duration_seconds is not None and version.visit_duration_seconds < 0:
        problems.append("游览时长为负数")

    raw = version.open_windows
    if raw in (None, ""):
        raw = []
    if not isinstance(raw, (list, tuple)):
        problems.append("开放窗口不是数组")
        return problems
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            problems.append(f"开放窗口第 {index} 项不是 [开始, 结束]")
            continue
        for side, name in ((item[0], "开始"), (item[1], "结束")):
            if isinstance(side, bool) or not isinstance(side, int):
                problems.append(f"开放窗口第 {index} 项的{name}不是整数秒")
                break
            if not 0 <= side < 86400:
                problems.append(f"开放窗口第 {index} 项的{name}超出当日范围")
                break
        else:
            if item[0] >= item[1]:
                problems.append(f"开放窗口第 {index} 项的开始不早于结束")

    start, end = version.entry_window_start_sod, version.entry_window_end_sod
    if (start is None) != (end is None):
        problems.append("入园区间只给了一半")
    elif start is not None and start >= end:
        problems.append("入园区间开始不早于结束")
    return problems


def _window_resolution_for_version(version: PlaceVersion, applicable_date) -> dict | None:
    from catalog.validity import apply_reference_period
    return apply_reference_period(version, applicable_date, _resolve_window_source(version, applicable_date))


def _resolve_window_source(version: PlaceVersion, applicable_date) -> dict:
    """Resolve the selected immutable PlaceVersion for this request date.

    New real-catalog versions retain the original window input in provenance. Older
    imported and synthetic versions have no such field and keep their stored window.
    """

    metadata = version.source_metadata or {}
    provenance = metadata.get("provenance") or {}
    compiled = metadata.get("version") or {}
    raw = provenance.get("window_resolution_input")
    if not isinstance(raw, dict) or not raw:
        if not isinstance(compiled, dict) or not compiled:
            return {
                "applicable_date": str(applicable_date or ""),
                "status": version.window_status,
                "windows": [list(pair) for pair in (version.open_windows or [])],
                "last_entry_sod": version.last_entry_sod,
                "last_entry_status": "known" if version.last_entry_sod is not None else "unknown",
                "last_sale_sod": None,
                "last_sale_status": "unknown",
                "boundary_source": "stored_legacy",
                "note": "旧版本未保存窗口原始来源；沿用不可变PlaceVersion窗口。",
            }
        source_status = str(compiled.get("open_window_status") or version.window_status or "unknown")
        raw = {
            "status": "known" if source_status == "known" else "unknown",
            "windows": [],
            "display": compiled.get("open_window_display", ""),
            "days": compiled.get("closed_days", ""),
            "last_entry_display": compiled.get("last_cutoff_source_display") or compiled.get("last_entry_display", ""),
            "review_note": compiled.get("window_review_note", ""),
        }

    from experiments.realdata import parse_cutoffs, parse_open_entries, resolve_window

    display = str(raw.get("display") or "")
    cutoff_display = str(raw.get("last_entry_display") or raw.get("last_cutoff_source_display") or "")
    entries = parse_open_entries(display)
    cutoffs = parse_cutoffs(cutoff_display)
    date_specific = bool(raw.get("weekday_windows") or raw.get("applicable_date_ranges")) or any(
        item.get("date_range") or item.get("season") for item in entries
    ) or any(item.get("date_range") or item.get("season") for item in cutoffs["sales"] + cutoffs["entries"])
    if "活动期" in str(raw.get("review_note") or ""):
        date_specific = True

    raw_status = str(raw.get("status") or "unknown")
    if raw_status == "not_applicable" or version.window_status == "not_applicable":
        return {
            "applicable_date": str(applicable_date or ""),
            "status": "not_applicable",
            "windows": [],
            "last_entry_sod": None,
            "last_entry_status": "not_applicable",
            "last_sale_sod": None,
            "last_sale_status": "not_applicable",
            "boundary_source": "not_applicable",
            "note": "该PlaceVersion不适用景点营业窗口。",
        }

    if raw_status == "known" and not date_specific:
        windows = raw.get("windows") or [list(pair) for pair in (version.open_windows or [])]
        normalized = []
        for item in windows:
            if isinstance(item, dict):
                start, end = item.get("open_start_sod"), item.get("open_end_sod")
                label = str(item.get("label") or "")
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                start, end = item
                label = ""
            else:
                continue
            if isinstance(start, int) and not isinstance(start, bool) and isinstance(end, int) and not isinstance(end, bool):
                normalized.append({"open_start_sod": start, "open_end_sod": end, "label": label})
        if normalized:
            last_entry = version.last_entry_sod
            last_sale = compiled.get("last_sale_sod") if isinstance(compiled, dict) else None
            return {
                "applicable_date": str(applicable_date or ""),
                "status": "known",
                "windows": normalized,
                "last_entry_sod": last_entry,
                "last_entry_status": (compiled.get("last_entry_status") if isinstance(compiled, dict) else None) or ("known" if last_entry is not None else "unknown"),
                "last_entry_display": (compiled.get("last_entry_display") if isinstance(compiled, dict) else "") or cutoff_display,
                "last_sale_sod": last_sale,
                "last_sale_status": (compiled.get("last_sale_status") if isinstance(compiled, dict) else None) or ("known" if last_sale is not None else "unknown"),
                "last_sale_display": (compiled.get("last_sale_display") if isinstance(compiled, dict) else ""),
                "cutoff_source_display": cutoff_display,
                "boundary_source": "stored_known",
                "note": "静态PlaceVersion窗口；无日期或星期分档条件。",
            }

    if not applicable_date:
        return {
            "applicable_date": "",
            "status": "pending_source",
            "windows": [],
            "last_entry_sod": None,
            "last_entry_status": "pending_source",
            "last_sale_sod": None,
            "last_sale_status": "pending_source",
            "boundary_source": "missing_request_date",
            "note": "该版本带日期/星期适用条件，但本次请求没有适用日期。",
        }
    return resolve_window({"window": raw}, on_date=str(applicable_date))


def _node_from(
    place: Place,
    version: PlaceVersion,
    tags: tuple[str, ...] | None = None,
    *,
    window_resolution: dict | None = None,
    rest_node_codes=(),
) -> NodeSnapshot:
    resolution = window_resolution or _window_resolution_for_version(version, None)
    raw_windows = resolution.get("windows") if resolution else (version.open_windows or [])
    windows = []
    for item in raw_windows or ():
        if isinstance(item, dict):
            start, end = item.get("open_start_sod"), item.get("open_end_sod")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            start, end = item
        else:
            continue
        if start is not None and end is not None:
            windows.append(Interval(int(start), int(end)))
    window_status = resolution.get("status", version.window_status) if resolution else version.window_status
    last_entry = resolution.get("last_entry_sod") if resolution else version.last_entry_sod
    entry_window = None
    if version.entry_window_start_sod is not None and version.entry_window_end_sod is not None:
        entry_window = Interval(int(version.entry_window_start_sod), int(version.entry_window_end_sod))
    if tags is None:
        tags = tuple(sorted(tag.slug for tag in place.tags.all()))
    selected_rest = {str(code) for code in (rest_node_codes or ())}
    permission_known = getattr(version, "rest_allowed_status", "unknown") == "known"
    if selected_rest:
        rest_allowed = place.code in selected_rest and permission_known and version.rest_allowed is True
    else:
        rest_allowed = permission_known and version.rest_allowed is True
    return NodeSnapshot(
        node_id=place.code,
        name=place.name,
        kind=place.kind,
        enabled=place.is_enabled,
        tags=tuple(sorted(tags)),
        ticket=Money(_status(version.ticket_status), version.ticket_cents),
        visit_duration=Duration(_status(version.duration_status), version.visit_duration_seconds),
        open_windows=tuple(windows),
        open_windows_status=_status(str(window_status)),
        requires_reservation=version.requires_reservation,
        rest_allowed=rest_allowed,
        last_entry_sod=last_entry,
        entry_window=entry_window,
    )


def build_snapshot(
    *,
    condition,
    order,
    extra_places=(),
    frozen_versions: dict | None = None,
    frozen_legs: dict | None = None,
    frozen_tags: dict | None = None,
    applicable_date=None,
) -> CalcSnapshot:
    """按条件、顺序与执行状态挑出需要的节点与路段，并记录实际使用的版本 id。"""

    frozen_versions = dict(frozen_versions or {})
    frozen_legs = dict(frozen_legs or {})
    frozen_tags = dict(frozen_tags or {})
    effective_date = applicable_date or condition.trip_date or getattr(getattr(condition, "trip", None), "trip_date", None)
    effective_date = str(effective_date) if effective_date else ""
    rest_node_codes = tuple(dict.fromkeys(str(code) for code in (getattr(condition, "rest_node_codes", []) or [])))

    codes: set[str] = {condition.origin.code}
    destination = getattr(getattr(condition, "trip", None), "day_destination", None)
    if destination is not None:
        codes.add(destination.code)
    codes.update(str(code) for code in (condition.candidate_codes or []))
    codes.update(str(code) for code in (condition.must_visit_codes or []))
    codes.update(rest_node_codes)
    codes.update(str(code) for code in order)
    codes.update(place.code for place in extra_places if place is not None)
    codes.update(frozen_versions.keys())

    places = {place.code: place for place in Place.objects.filter(code__in=codes).prefetch_related("tags")}
    notes: list[str] = []
    nodes: list[NodeSnapshot] = []
    used_versions: dict[str, int] = {}
    used_tags: dict[str, list] = {}
    window_resolutions: dict[str, dict] = {}

    for code in sorted(codes):
        place = places.get(code)
        if place is None:
            notes.append(f"缺少节点资料：{code}")
            continue
        if code in frozen_versions:
            version = place.version_by_id(frozen_versions.get(code))
            if version is None:
                # 冻结项缺失必须显式失败，不能回退到最新资料蒙混
                notes.append(f"冻结的资料版本已不存在：{code} v{frozen_versions[code]}")
                continue
        else:
            version = place.latest_version()
        if version is None:
            notes.append(f"缺少资料版本：{code}")
            continue
        data_problems = _window_problems(version)
        if data_problems:
            notes.append(f"资料不合法（{place.name} v{version.version_no}）：" + "；".join(data_problems))
            continue
        used_versions[code] = version.pk
        window_resolution = _window_resolution_for_version(version, effective_date)
        if window_resolution is not None:
            window_resolutions[code] = window_resolution
        node = _node_from(
            place,
            version,
            frozen_tags.get(code) if code in frozen_tags else None,
            window_resolution=window_resolution,
            rest_node_codes=rest_node_codes,
        )
        if destination is not None and code in {condition.origin.code, destination.code}:
            node = replace(node, kind="origin")
        used_tags[code] = list(node.tags)
        nodes.append(node)

    legs: list[LegSnapshot] = []
    used_legs: dict[str, int] = {}
    latest_legs = {}
    frozen_rows = {}
    if destination is not None:
        place_ids = [place.pk for place in places.values()]
        rows = TransportLeg.objects.filter(from_place_id__in=place_ids, to_place_id__in=place_ids)
        for leg in rows.order_by("from_place_id", "to_place_id", "-version_no"):
            latest_legs.setdefault((leg.from_place_id, leg.to_place_id), leg)
        frozen_rows = TransportLeg.objects.in_bulk(frozen_legs.values())
    for source_code in sorted(codes):
        source = places.get(source_code)
        if source is None:
            continue
        for target_code in sorted(codes):
            if source_code == target_code:
                continue
            target = places.get(target_code)
            if target is None:
                continue
            key = f"{source_code}->{target_code}"
            if key in frozen_legs:
                leg = (frozen_rows.get(int(frozen_legs[key])) if destination is not None
                       else TransportLeg.objects.filter(pk=frozen_legs[key]).first())
                if leg is None:
                    notes.append(f"冻结的路段版本已不存在：{key}")
                    continue
            else:
                leg = latest_legs.get((source.pk, target.pk)) if destination is not None else source.latest_leg_to(target)
            if leg is None:
                notes.append(f"缺少有向路段：{key}")
                continue
            if leg.seconds is None or leg.seconds <= 0:
                notes.append(f"路段耗时非法：{key}（{leg.seconds}）")
                continue
            used_legs[key] = leg.pk
            legs.append(LegSnapshot(source_code, target_code, leg.seconds))

    return CalcSnapshot(
        nodes=tuple(nodes),
        legs=tuple(legs),
        used_versions=used_versions,
        used_legs=used_legs,
        used_tags=used_tags,
        catalog_revision=CatalogState.current(),
        notes=tuple(notes),
        window_resolutions=window_resolutions,
    )


def reservation_codes(condition, trip_date) -> tuple[tuple[str, ...], bool]:
    """预约陈述绑定条件确认时的行程日期；日期不一致时不沿用，返回 stale=True。"""

    statements = condition.reservation_statements or {}
    places = [str(code) for code in statements.get("places", [])]
    if not places:
        return (), False
    if str(statements.get("date", "")) != str(trip_date):
        return (), True
    return tuple(places), False


def rest_intervals(condition) -> tuple[Interval, ...]:
    result = []
    for item in condition.rest_intervals or []:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            label = str(item[2]) if len(item) > 2 else REST_LABEL_DEFAULT
            result.append(Interval(int(item[0]), int(item[1]), label))
    return tuple(result)


def build_execution(trip, condition) -> ExecutionSnapshot | None:
    """把执行事实转成 tripcalc 的显式输入；未开始的行程没有执行事实。"""

    visits = tuple(
        VisitRecord(
            node_id=visit.place.code,
            arrive_sod=visit.arrive_sod,
            visit_start_sod=visit.visit_start_sod,
            leave_sod=visit.leave_sod,
            result=visit.result or None,
        )
        for visit in trip.visits.select_related("place")
    )
    payments = tuple(
        Payment(
            node_id=payment.place.code,
            amount=Money.known(payment.amount_cents) if payment.amount_known else Money.unknown(),
        )
        for payment in trip.payments.select_related("place")
    )
    rests_done = tuple(
        Interval(fact.start_sod, fact.end_sod, fact.note or REST_LABEL_DEFAULT)
        for fact in trip.rest_facts.filter(kind="done")
    )
    rests_missed = tuple(
        Interval(fact.start_sod, fact.end_sod, fact.note or REST_LABEL_DEFAULT)
        for fact in trip.rest_facts.filter(kind="missed")
    )
    deviations = tuple(
        HistoryDeviation(
            kind=deviation.kind,
            detail=deviation.detail,
            amount_cents=deviation.amount_cents,
            seconds=deviation.seconds,
        )
        for deviation in trip.deviations.all()
    )

    # 活动状态来自“实际开始且未结束”，与是否填了预计离开无关
    activity = None
    if trip.current_activity_place_id and trip.estimated_leave_sod is not None:
        visit = trip.visits.filter(place_id=trip.current_activity_place_id).first()
        if visit is not None and visit.visit_start_sod is not None:
            activity = CurrentActivity(
                node_id=visit.place.code,
                visit_start_sod=visit.visit_start_sod,
                estimated_leave_sod=trip.estimated_leave_sod,
            )

    current_location = trip.reported_location or condition.origin
    if activity is not None:
        # 正在游览时人就在该景点：当前地点必须与当前活动一致，否则输入自相矛盾
        current_location = trip.current_activity_place
    planning_start = trip.reported_current_sod if trip.reported_current_sod is not None else 0
    if not trip.current_activity_place_id and trip.estimated_leave_sod is not None:
        # A user may wait at a confirmed location without reporting a visit start.
        # Only the future plan starts later; actual time and visit facts stay untouched.
        planning_start = max(planning_start, trip.estimated_leave_sod)
    return ExecutionSnapshot(
        current_sod=planning_start,
        current_location_id=current_location.code,
        visits=visits,
        payments=payments,
        current_activity=activity,
        rests_done=rests_done,
        rests_missed=rests_missed,
        history_deviations=deviations,
    )


def build_request(
    *,
    trip,
    condition,
    order,
    snapshot: CalcSnapshot,
    mode: str,
    request_id: str = "",
) -> CalcRequest:
    effective_date = condition.trip_date or trip.trip_date
    reserved, _stale = reservation_codes(condition, effective_date)
    destination = getattr(trip, "day_destination", None)
    common = dict(
        request_id=request_id or f"trip-{trip.pk}",
        date=str(effective_date),
        origin_id=condition.origin.code,
        deadline_sod=condition.deadline_sod,
        budget_cents=condition.budget_cents,
        candidate_ids=tuple(str(code) for code in (condition.candidate_codes or [])),
        must_visit_ids=tuple(str(code) for code in (condition.must_visit_codes or [])),
        interest_tags=tuple(str(tag) for tag in (condition.interest_tags or [])),
        confirmed_reservation_ids=reserved,
        rest_intervals=rest_intervals(condition),
        nodes=snapshot.nodes,
        legs=snapshot.legs,
        order=tuple(str(code) for code in order),
        destination_id=destination.code if destination else None,
        allow_empty_day=destination is not None,
    )
    if mode == MODE_REMAINING:
        return CalcRequest(
            mode=MODE_REMAINING,
            depart_sod=0,
            execution=build_execution(trip, condition),
            **common,
        )
    return CalcRequest(mode=MODE_INITIAL, depart_sod=condition.depart_sod, execution=None, **common)


def adapter_conflicts(*, trip, condition) -> list[dict]:
    """适配层补充的阻断项：T1 不感知行程状态，这里显式给出。"""

    conflicts: list[dict] = []
    if trip.current_activity_place_id and trip.estimated_leave_sod is None:
        place = trip.current_activity_place
        conflicts.append(
            {
                "code": "CURRENT_ACTIVITY_NEEDS_FORECAST",
                "message": (
                    f"{place.name} 仍在游览但还没有预计离开时间；"
                    "请报告预计离开，或报告实际离开与游览结果后再核算剩余行程。"
                ),
                "node_id": place.code,
                "from_node_id": None,
                "to_node_id": None,
            }
        )
    statements = condition.reservation_statements or {}
    effective_date = str(condition.trip_date or trip.trip_date)
    if statements.get("places") and str(statements.get("date", "")) != effective_date:
        conflicts.append(
            {
                "code": "RESERVATION_STATEMENT_STALE",
                "message": (
                    f"预约陈述绑定的是 {statements.get('date')}，与本次条件日期 {effective_date} 不一致；"
                    "请重新确认预约。"
                ),
                "node_id": None,
                "from_node_id": None,
                "to_node_id": None,
            }
        )
    if condition.trip_date and condition.trip_date != trip.trip_date:
        conflicts.append(
            {
                "code": "CONDITION_DATE_STALE",
                "message": (
                    f"当前确认条件基于 {condition.trip_date}，行程日期已改为 {trip.trip_date}；"
                    "请重新确认条件与预约后再核算。"
                ),
                "node_id": None,
                "from_node_id": None,
                "to_node_id": None,
            }
        )
    return conflicts


def readiness_conflicts(
    *,
    order,
    origin_code=None,
    trip_date=None,
    used_versions=None,
    confirmed_reservation_codes=(),
    rest_node_codes=(),
    candidate_codes=(),
    window_resolutions=None,
) -> list[dict]:
    """Shared business readiness rules for manual calculation, GA and adoption.

    Unknown reservation requirements remain blocking unless the user supplied a
    date-bound confirmation. Unknown rest permission is only checked when the user
    explicitly selected that location for fixed rest; visit-only nodes are not rest
    placements. Date-scoped window/cutoff rules are checked for the same request date.
    """

    from catalog.models import Place, PlaceVersion
    from catalog.rules import closure_reason

    versions = {str(code): value for code, value in (used_versions or {}).items()}
    attractions = [str(code) for code in (order or [])]
    origin = str(origin_code) if origin_code else None
    confirmed = {str(code) for code in (confirmed_reservation_codes or ())}
    rest_ids = tuple(dict.fromkeys(str(code) for code in (rest_node_codes or ())))
    candidate_scope = {str(code) for code in (candidate_codes or attractions)}
    if origin:
        candidate_scope.add(origin)
    resolved_windows = {str(code): value for code, value in (window_resolutions or {}).items()}

    def version_of(place, code):
        version_id = versions.get(code)
        if version_id:
            found = PlaceVersion.objects.filter(pk=version_id, place=place).first()
            if found is not None:
                return found
        return place.latest_version()

    def block(code, place, *, is_origin: bool) -> list[dict]:
        found: list[dict] = []
        if not place.planning_allowed or place.verification_status == "pending_verification":
            found.append(
                {
                    "code": "CATALOG_NOT_PLANNABLE",
                    "message": (
                        f"{place.name}（{code}）仍是待核实/不可规划资料；"
                        "请先核实票价、时窗、接驳等字段，或从候选中移除该节点。"
                    ),
                    "node_id": code,
                    "from_node_id": None,
                    "to_node_id": None,
                }
            )
            return found
        if is_origin and place.kind != "origin":
            # A lodging reference is a transport endpoint, not admission to the venue.
            return found
        version = version_of(place, code)
        if version is None:
            return found
        if not is_origin and getattr(version, "requires_reservation_status", "unknown") == "unknown" and code not in confirmed:
            found.append(
                {
                    "code": "PLACE_RULES_UNKNOWN",
                    "message": (
                        f"{place.name}（{code}）是否需要预约尚未核实；"
                        "未知不能当作「不需要预约」，请先补齐资料或明确确认本次预约情况。"
                    ),
                    "node_id": code,
                    "from_node_id": None,
                    "to_node_id": None,
                }
            )
        resolution = resolved_windows.get(code)
        if resolution and resolution.get("status") in {"unknown", "pending_source"}:
            found.append(
                {
                    "code": "DATE_WINDOW_PENDING",
                    "message": (
                        f"{place.name}（{code}）在 {trip_date} 没有唯一适用的开放时窗；"
                        f"{resolution.get('note') or '请按本次日期核实来源'}"
                    ),
                    "node_id": code,
                    "from_node_id": None,
                    "to_node_id": None,
                }
            )
        elif resolution and resolution.get("last_entry_status") == "pending_source":
            found.append(
                {
                    "code": "DATE_WINDOW_PENDING",
                    "message": (
                        f"{place.name}（{code}）在 {trip_date} 的停止入园/入馆时刻未能唯一绑定；"
                        f"{resolution.get('last_entry_display') or resolution.get('note') or '需按本次日期核实'}"
                    ),
                    "node_id": code,
                    "from_node_id": None,
                    "to_node_id": None,
                }
            )
        from catalog.validity import reference_needs_review
        reason = "" if reference_needs_review(resolution) else closure_reason(
            closure_rules=getattr(version, "closure_rules", None),
            place_name=place.name,
            trip_date=trip_date,
        )
        if reason:
            found.append(
                {
                    "code": "PLACE_CLOSED_ON_DATE",
                    "message": reason + " 请改期或调整顺序。",
                    "node_id": code,
                    "from_node_id": None,
                    "to_node_id": None,
                }
            )
        return found

    wanted = ([origin] if origin else []) + attractions + list(rest_ids)
    if not wanted:
        return []
    places = {place.code: place for place in Place.objects.filter(code__in=set(wanted))}
    conflicts: list[dict] = []
    scoped_codes = set(candidate_scope)
    if origin:
        scoped_codes.add(origin)
    catalog_sources = set(
        Place.objects.filter(code__in=scoped_codes).values_list("dataset_id", "is_synthetic")
    )
    if len(catalog_sources) > 1:
        conflicts.append(
            {
                "code": "CATALOG_DATASET_MISMATCH",
                "message": "本次候选和预设起点来自不同资料组；不能混用各自的交通路段，请按同一资料组重新确认条件。",
                "node_id": None,
                "from_node_id": None,
                "to_node_id": None,
            }
        )
    if origin and origin in places:
        conflicts += block(origin, places[origin], is_origin=True)
    for code in attractions:
        place = places.get(code)
        if place is None:
            continue  # 缺节点由 build_snapshot 的 notes 报 CATALOG_DATA_INVALID
        conflicts += block(code, place, is_origin=False)

    for code in rest_ids:
        if code not in candidate_scope:
            conflicts.append(
                {
                    "code": "REST_NODE_OUT_OF_SCOPE",
                    "message": f"所选固定休息地点 {code} 不在本次候选或预设起点中。",
                    "node_id": None,
                    "rest_node_id": code,
                    "from_node_id": None,
                    "to_node_id": None,
                }
            )
            continue
        place = places.get(code)
        if place is None:
            conflicts.append(
                {
                    "code": "REST_NODE_MISSING",
                    "message": f"所选固定休息地点 {code} 缺少资料，不能安排休息。",
                    "node_id": None,
                    "rest_node_id": code,
                    "from_node_id": None,
                    "to_node_id": None,
                }
            )
            continue
        version = version_of(place, code)
        if version is None:
            continue
        status = getattr(version, "rest_allowed_status", "unknown")
        if status == "unknown":
            conflicts.append(
                {
                    "code": "REST_PERMISSION_UNKNOWN",
                    "message": (
                        f"你选择的休息地点 {place.name}（{code}）休息许可未知；"
                        "不能把未知当成允许或禁止，请改选起点或资料明确允许的地点。"
                    ),
                    "node_id": None,
                    "rest_node_id": code,
                    "from_node_id": None,
                    "to_node_id": None,
                }
            )
        elif version.rest_allowed is not True:
            conflicts.append(
                {
                    "code": "REST_PERMISSION_DENIED",
                    "message": f"你选择的休息地点 {place.name}（{code}）资料明确为不允许安排休息。",
                    "node_id": None,
                    "rest_node_id": code,
                    "from_node_id": None,
                    "to_node_id": None,
                }
            )
    return conflicts

def run_calculation(
    *,
    trip,
    condition,
    order,
    mode,
    extra_places=(),
    frozen_versions=None,
    frozen_legs=None,
    frozen_tags=None,
):
    """业务入口统一调用点：返回 (CalcResult, CalcSnapshot, 适配层阻断项)。

    资料变化检测：计算前后各读一次 catalog revision，若不一致说明核算用的是混合快照，
    直接报错而不是产出一个不可信的结论。
    """

    from .errors import CatalogUpdated

    revision_before = CatalogState.current()
    effective_date = condition.trip_date or trip.trip_date
    reserved, _stale = reservation_codes(condition, effective_date)
    snapshot = build_snapshot(
        condition=condition,
        applicable_date=effective_date,
        order=order,
        extra_places=extra_places,
        frozen_versions=frozen_versions,
        frozen_legs=frozen_legs,
        frozen_tags=frozen_tags,
    )
    request = build_request(trip=trip, condition=condition, order=order, snapshot=snapshot, mode=mode)
    result = calculate(request)
    revision_after = CatalogState.current()
    if revision_before != revision_after:
        raise CatalogUpdated(
            "公共资料在核算过程中发生了变化，本次结论不可信，请重新核算。",
            before=revision_before,
            after=revision_after,
        )
    extra = adapter_conflicts(trip=trip, condition=condition)
    extra += readiness_conflicts(
        order=order,
        origin_code=condition.origin.code if condition.origin_id else None,
        trip_date=effective_date,
        used_versions=snapshot.used_versions,
        confirmed_reservation_codes=reserved,
        rest_node_codes=getattr(condition, "rest_node_codes", []),
        candidate_codes=condition.candidate_codes,
        window_resolutions=snapshot.window_resolutions,
    )
    return result, snapshot, extra

def result_to_dict(
    result: CalcResult,
    extra_conflicts=(),
    notes=(),
    *,
    window_resolutions=None,
    dataset_note: str | None = None,
) -> dict:
    """把 CalcResult 落成可持久化的 JSON 快照（模板只读这一份）。"""

    payload = {
        "fully_calculable": result.fully_calculable,
        "timeline_feasible": result.timeline_feasible,
        "future_hard_constraints_passed": result.future_hard_constraints_passed,
        "budget_passed": result.budget_passed,
        "formally_passed": result.formally_passed,
        "return_only": result.return_only,
        "return_only_eligible": result.return_only_eligible,
        "mode": result.mode,
        "dataset_note": str(dataset_note or result.dataset_note),
        "window_resolutions": {str(code): dict(value) for code, value in (window_resolutions or {}).items()},
        "timeline_start_sod": result.timeline_start_sod,
        "return_sod": result.return_sod,
        "finish_sod": result.finish_sod,
        "deadline_sod": result.deadline_sod,
        "deadline_overrun_seconds": result.deadline_overrun_seconds,
        "total_drive_seconds": result.total_drive_seconds,
        "total_wait_seconds": result.total_wait_seconds,
        "total_visit_seconds": result.total_visit_seconds,
        "total_rest_seconds": result.total_rest_seconds,
        "interest_score": result.interest_score,
        "planned_node_ids": list(result.planned_node_ids),
        "must_visit_satisfied_ids": list(result.must_visit_satisfied_ids),
        "must_visit_unmet_ids": list(result.must_visit_unmet_ids),
        "paid_total_cents": result.paid_total_cents,
        "future_due_total_cents": result.future_due_total_cents,
        "cumulative_ticket_cents": result.cumulative_ticket_cents,
        "budget_cents": result.budget_cents,
        "budget_overrun_cents": result.budget_overrun_cents,
        "hard_violation_count": result.hard_violation_count,
        "segments": [
            {
                "kind": segment.kind,
                "start_sod": segment.start_sod,
                "end_sod": segment.end_sod,
                "node_id": segment.node_id,
                "from_node_id": segment.from_node_id,
                "to_node_id": segment.to_node_id,
                "label": segment.label,
                "is_prediction": segment.is_prediction,
            }
            for segment in result.segments
        ],
        "ticket_lines": [
            {"node_id": line.node_id, "source": line.source, "cents": line.cents} for line in result.ticket_lines
        ],
        "interest_lines": [
            {"node_id": line.node_id, "matched_tags": list(line.matched_tags), "score": line.score}
            for line in result.interest_lines
        ],
        "conflicts": [
            {
                "code": conflict.code,
                "message": conflict.message,
                "node_id": conflict.node_id,
                "from_node_id": conflict.from_node_id,
                "to_node_id": conflict.to_node_id,
            }
            for conflict in result.conflicts
        ],
        "deviations": [
            {"code": deviation.code, "message": deviation.message, "node_id": deviation.node_id}
            for deviation in result.deviations
        ],
        "errors": [
            {"code": error.code, "message": error.message, "detail": str(error.detail) if error.detail else ""}
            for error in result.errors
        ],
    }
    extra = [dict(item) for item in extra_conflicts]
    # 资料缺失或结构不合法：显式报出，不能静默过滤后当成完整数据
    extra.extend(
        {
            "code": "CATALOG_DATA_INVALID",
            "message": f"资料缺失或不合法：{note}；请先修好公共资料再核算。",
            "node_id": None,
            "from_node_id": None,
            "to_node_id": None,
        }
        for note in notes
    )
    if extra:
        payload["conflicts"] = list(payload["conflicts"]) + extra
        payload["future_hard_constraints_passed"] = False
        payload["formally_passed"] = False
    return payload


def dependency_problems(*, trip, used_versions, used_legs, mode, order=(), origin_code=None) -> list[str]:
    """本次核算绑定的资料依据是否仍是当前有效依据。

    - 未开始（initial）：必须等于各节点/路段的当前最新版本。
    - 执行中（remaining）：冻结过的节点/路段必须等于**冻结依据**，不强制变成最新；
      新加入的候选必须等于当前最新版本；任何被停用的节点都不能用于新计划。
    - 只检查**本次计划真正排进行程**的节点与相邻路段：候选清单里没被排进来的景点
      被停用，不应连带阻断一个与它无关的计划。
    """

    problems: list[str] = []
    # 一旦开始执行，依据就以冻结为准（无论当时采用的是什么模式的计划）
    use_frozen = trip.status == IN_PROGRESS
    frozen_versions = dict(trip.frozen_versions or {}) if use_frozen else {}
    frozen_legs = dict(trip.frozen_legs or {}) if use_frozen else {}

    scheduled = {str(code) for code in order}
    if origin_code:
        scheduled.add(str(origin_code))
    sequence = ([str(origin_code)] if origin_code else []) + [str(code) for code in order]
    destination = getattr(trip, "day_destination", None)
    if destination is not None:
        scheduled.add(destination.code)
        sequence.append(destination.code)
    needed_legs = {f"{source}->{target}" for source, target in zip(sequence, sequence[1:])}

    for code, version_id in sorted((used_versions or {}).items()):
        if scheduled and code not in scheduled:
            continue
        place = Place.objects.filter(code=code).first()
        if place is None:
            problems.append(f"{code}（节点已不存在）")
            continue
        if not place.is_enabled:
            problems.append(f"{code}（已停用，不能用于新计划）")
            continue
        if code in frozen_versions:
            if int(version_id) != int(frozen_versions[code]):
                problems.append(f"{code}（与执行中冻结的资料依据不一致）")
            continue
        latest = place.latest_version()
        if latest is None or int(latest.pk) != int(version_id):
            problems.append(f"{code}（资料已更新，需重新核算）")

    for key, leg_id in sorted((used_legs or {}).items()):
        if needed_legs and key not in needed_legs:
            continue
        from_code, _, to_code = key.partition("->")
        source = Place.objects.filter(code=from_code).first()
        target = Place.objects.filter(code=to_code).first()
        if source is None or target is None:
            problems.append(f"{key}（端点已不存在）")
            continue
        if key in frozen_legs:
            if int(leg_id) != int(frozen_legs[key]):
                problems.append(f"{key}（与执行中冻结的路段依据不一致）")
            continue
        latest = source.latest_leg_to(target)
        if latest is None or int(latest.pk) != int(leg_id):
            problems.append(f"{key}（路段已更新，需重新核算）")

    return problems


def _fmt(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, list):
        return "；".join(f"{int(item[0])}-{int(item[1])}" for item in value if len(item) == 2) or "无"
    return str(value)


DIFF_FIELDS = (
    ("ticket_cents", "标准票价（分）"),
    ("ticket_status", "票价状态"),
    ("visit_duration_seconds", "完整游览（秒）"),
    ("duration_status", "时长状态"),
    ("open_windows", "开放窗口（当日秒）"),
    ("window_status", "开放窗口状态"),
    ("requires_reservation", "要求预约"),
    ("rest_allowed", "允许安排休息"),
    ("last_entry_sod", "最晚入园（秒）"),
)


def catalog_version_diff(used_versions, used_legs) -> list[dict]:
    """列出已采用/预览所用资料与当前最新资料的具体字段差异（供开始前确认）。"""

    rows: list[dict] = []
    for code, version_id in sorted((used_versions or {}).items()):
        place = Place.objects.filter(code=code).first()
        if place is None:
            rows.append({"target": code, "field": "节点", "old": f"v{version_id}", "new": "节点已不存在"})
            continue
        old = place.version_by_id(version_id)
        new = place.latest_version()
        if old is None:
            rows.append(
                {
                    "target": place.name,
                    "field": "资料版本",
                    "old": f"v{version_id} 已不存在",
                    "new": f"v{new.version_no}" if new is not None else "—",
                }
            )
        elif new is None or new.pk != old.pk:
            for field, label in DIFF_FIELDS:
                before, after = getattr(old, field), getattr(new, field)
                if before != after:
                    rows.append(
                        {
                            "target": place.name,
                            "field": label,
                            "old": _fmt(before),
                            "new": _fmt(after),
                            "old_version": old.version_no,
                            "new_version": new.version_no,
                        }
                    )
        if not place.is_enabled:
            rows.append({"target": place.name, "field": "当前启用", "old": "启用", "new": "已停用"})

    for key, leg_id in sorted((used_legs or {}).items()):
        from_code, _, to_code = key.partition("->")
        source = Place.objects.filter(code=from_code).first()
        target = Place.objects.filter(code=to_code).first()
        if source is None or target is None:
            continue
        old = TransportLeg.objects.filter(pk=leg_id).first()
        new = source.latest_leg_to(target)
        if old is None or new is None or old.pk != new.pk:
            rows.append(
                {
                    "target": f"{from_code} → {to_code}",
                    "field": "路段耗时（秒）",
                    "old": getattr(old, "seconds", "—"),
                    "new": getattr(new, "seconds", "—"),
                }
            )
    return rows


def catalog_revision() -> int:
    return CatalogState.current()


# 兼容旧引用：只比较“是否等于当前最新版本”的旧语义仍保留给未开始的场景。
def missing_versions(used_versions: dict) -> list[str]:
    changed: list[str] = []
    for code, version_id in (used_versions or {}).items():
        place = Place.objects.filter(code=code).first()
        if place is None:
            changed.append(f"{code}（节点已不存在）")
            continue
        latest = place.latest_version()
        if latest is None or int(latest.pk) != int(version_id):
            changed.append(code)
    return changed
