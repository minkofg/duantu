"""遗传算法与 Django 的接缝：快照编译、运行持久化、预览生成。

事务边界：
- 快照准备、GA 搜索、最终完整核算全部在事务外；
- 保存运行与创建预览放在同一个短事务里，用带预期修订号的条件更新取得写资格，
  再复核本人归属、行程状态、当前条件、行程修订号与资料依据；任一变化则把这次运行
  记为过期并拒绝覆盖新状态；
- 不假设 SQLite 有行锁，也不盲目重试。
"""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from catalog.models import CatalogState
from catalog.presentation import dataset_public_note
from routesearch import (
    ALGORITHM_VERSION,
    DEFAULT_PARAMS,
    MODE_INITIAL,
    MODE_REMAINING,
    SOURCE_DEVELOPMENT,
    SOURCE_MANUAL,
    STATUS_FAILED,
    STATUS_NO_FEASIBLE,
    STATUS_SUCCEEDED,
    STOP_WALL_CLOCK,
    SearchInput,
    SearchParamError,
    SearchParams,
    build_request,
    determinism_note,
    input_from_dict,
    input_to_dict,
    run_measured_search,
)
from tripcalc import calculate

from . import calc_adapter, request_log
from .errors import InvalidInput, NotFoundOrForbidden, StaleRevision, StateNotAllowed
from .idempotency import run_idempotent
MIN_SEED = 1

from .models import (
    ConditionVersion,
    PlanKind,
    PlanMode,
    PlanVersion,
    Preview,
    SearchRun,
    SearchSource,
    SearchStatus,
    Trip,
    TripStatus,
)
MAX_SEED = 2**31 - 1
DEV_SEED = 20261025


# --------------------------------------------------------------------------- #
# 快照编译
# --------------------------------------------------------------------------- #


def searchable_ids(trip: Trip, condition: ConditionVersion) -> tuple[str, ...]:
    """可变基因允许出现的候选：剔除已实际访问与当前活动景点。

    已到达过、已完成、中途离开与当前活动都作为固定事实交给统一核算，
    不进入可变基因，也不会被搜索重新游览。
    """

    fixed = set(trip.visits.values_list("place__code", flat=True)) if trip.pk else set()
    if trip.current_activity_place_id:
        fixed.add(trip.current_activity_place.code)
    return tuple(code for code in condition.candidate_codes if code not in fixed)


def compile_search_input(
    *,
    trip: Trip,
    condition: ConditionVersion,
    mode: str,
    seed_routes: tuple[tuple[str, ...], ...] = (),
    seed_sources: tuple[str, ...] = (),
) -> tuple[SearchInput, calc_adapter.CalcSnapshot]:
    """把当前条件、资料与执行事实编译成不可变搜索输入。

    区分两件事：
    - 可变基因只含仍可规划的候选（已访问与当前活动剔除）；
    - 完整条件（全部候选与全部必去要求）进入统一核算请求，
      所以中途离开的必去景点不会从约束里消失。
    适配层阻断项（例如当前活动缺预计离开、预约日期失效）也一并带进评价与最终复核。
    """

    in_progress = trip.status == TripStatus.IN_PROGRESS
    effective_date = condition.trip_date or trip.trip_date
    searchable = searchable_ids(trip, condition)
    extra = [trip.reported_location] if trip.reported_location_id else []
    snapshot = calc_adapter.build_snapshot(
        condition=condition,
        order=searchable,
        applicable_date=effective_date,
        extra_places=extra,
        frozen_versions=trip.frozen_versions if in_progress else None,
        frozen_legs=trip.frozen_legs if in_progress else None,
        frozen_tags=trip.frozen_tags if in_progress else None,
    )
    reserved, _stale = calc_adapter.reservation_codes(condition, effective_date)
    execution = calc_adapter.build_execution(trip, condition) if in_progress else None
    # 逐节点资料完备性/闭馆阻断：与人工核算用同一个判定入口、同一份快照版本依据，
    # 因此 GA/AI 不会在「人工已拒绝」的节点上产出绿色预览。按路线成员生效。
    readiness = calc_adapter.readiness_conflicts(
        order=tuple(str(code) for code in condition.candidate_codes),
        origin_code=condition.origin.code,
        trip_date=effective_date,
        used_versions=snapshot.used_versions,
        confirmed_reservation_codes=reserved,
        rest_node_codes=getattr(condition, "rest_node_codes", []),
        candidate_codes=condition.candidate_codes,
        window_resolutions=snapshot.window_resolutions,
    )
    node_blocks = tuple(
        (str(item["node_id"]), item) for item in readiness if item.get("node_id")
    )
    input_conflicts = tuple(item for item in readiness if not item.get("node_id"))
    search_input = SearchInput(
        mode=mode,
        date=str(effective_date),
        origin_id=condition.origin.code,
        depart_sod=condition.depart_sod,
        deadline_sod=condition.deadline_sod,
        budget_cents=condition.budget_cents,
        interest_tags=tuple(str(tag) for tag in condition.interest_tags),
        reservation_ids=tuple(reserved),
        rest_intervals=calc_adapter.rest_intervals(condition),
        nodes=snapshot.nodes,
        legs=snapshot.legs,
        searchable_ids=searchable,
        candidate_ids=tuple(str(code) for code in condition.candidate_codes),
        must_visit_ids=tuple(str(code) for code in condition.must_visit_codes),
        adapter_conflicts=tuple(calc_adapter.adapter_conflicts(trip=trip, condition=condition)) + input_conflicts,
        node_blocks=node_blocks,
        seed_routes=tuple(tuple(str(code) for code in route) for route in seed_routes),
        seed_sources=tuple(str(item) for item in seed_sources),
        execution=execution,
        dataset_note=dataset_public_note(condition.origin.dataset),
        request_id=f"trip-{trip.pk}-{mode}",
        destination_id=trip.day_destination.code if trip.day_destination_id else None,
        allow_empty_day=trip.day_destination_id is not None,
    )
    return search_input, snapshot


def mode_for(trip: Trip) -> str:
    """初始与剩余共用同一搜索核心，区别只来自输入。"""

    return MODE_REMAINING if trip.status == TripStatus.IN_PROGRESS else MODE_INITIAL


# --------------------------------------------------------------------------- #
# 参数
# --------------------------------------------------------------------------- #


def parse_params(data: dict) -> tuple[SearchParams, int]:
    """从表单读取参数与种子；范围校验与核心共用同一套上下限。"""

    def number(field: str, label: str, default):
        raw = data.get(field)
        if raw in (None, ""):
            return default
        try:
            return type(default)(raw)
        except (TypeError, ValueError):
            raise InvalidInput(f"{label}必须是数字。") from None

    params = SearchParams(
        population=number("population", "种群规模", DEFAULT_PARAMS.population),
        elites=number("elites", "精英数", DEFAULT_PARAMS.elites),
        tournament_size=number("tournament_size", "锦标赛规模", DEFAULT_PARAMS.tournament_size),
        crossover_rate=number("crossover_rate", "交叉率", DEFAULT_PARAMS.crossover_rate),
        mutation_rate=number("mutation_rate", "变异率", DEFAULT_PARAMS.mutation_rate),
        max_generations=number("max_generations", "最大代数", DEFAULT_PARAMS.max_generations),
        max_submissions=number("max_submissions", "内部评价预算", DEFAULT_PARAMS.max_submissions),
        wall_clock_limit_seconds=number(
            "wall_clock_limit_seconds", "时间上限", DEFAULT_PARAMS.wall_clock_limit_seconds
        ),
    )
    try:
        params.validated()
    except SearchParamError as exc:
        raise InvalidInput(str(exc)) from None

    seed = number("seed", "随机种子", DEV_SEED)
    if not MIN_SEED <= int(seed) <= MAX_SEED:
        raise InvalidInput(f"随机种子必须在 {MIN_SEED} 到 {MAX_SEED} 之间。")
    return params, int(seed)


def params_payload(params: SearchParams) -> dict:
    return params.as_dict()


# --------------------------------------------------------------------------- #
# 运行
# --------------------------------------------------------------------------- #


def run_genetic_search(
    *,
    user,
    trip: Trip,
    expected_revision: int,
    params: SearchParams,
    seed: int,
    request_key: str,
    source: str = SOURCE_MANUAL,
    seed_routes: tuple[tuple[str, ...], ...] = (),
    seed_sources: tuple[str, ...] = (),
    record=None,
    owns_record: bool = True,
) -> tuple[dict, bool]:
    """一次生成请求：搜索在事务外，保存与预览在同一短事务内。

    `record` 由 HTTP 入口在参数预检前建好并传入（这样非法参数也留痕）；
    不传时由本函数自建，供管理命令/受控实验入口使用。
    `owns_record=False` 表示本次只是同一请求标识的并发重复尝试：
    它绝不能落终态，只能在原记录上追加审计。
    来源在这里再规范化一次：调用方给什么字符串都不会落到 `SearchRun`/统计上。
    """

    source = request_log.normalise_source(source)
    mode = mode_for(trip)
    # 幂等载荷只含请求意图字段：算法参数、种子、来源与外部候选。
    # 不包含由当前状态推导出的 mode，否则「初始 → 执行中」之后同 key 重放会误判为换载荷。
    payload = {
        "action": "ga-search",
        "params": params.as_dict(),
        "seed": int(seed),
        "source": source,
        "seed_routes": [list(route) for route in seed_routes],
        "seed_sources": list(seed_sources),
    }
    # 请求级记录：预检前先留一条，终态在异常/结果里补写（不依赖 SearchRun 是否创建）
    if record is None:
        record, _created = request_log.start(
            owner=user,
            trip=trip,
            mode=mode,
            source=source,
            request_key=request_key,
            intent={"action": "ga-search", "params": params.as_dict(), "seed": int(seed), "source": source},
        )
        owns_record = True
    # 已结束的请求重投：重现原结论，不重新搜索、不额外调用、不改写原结果
    replay = request_log.terminal_replay(record)
    if replay is not None:
        return replay, True
    try:
        response, replayed = run_idempotent(
            owner=user,
            scope=f"ga:{trip.pk}",
            key=request_key,
            payload=payload,
            prepare=lambda: _prepare_search(
                trip=trip,
                expected_revision=expected_revision,
                mode=mode,
                params=params,
                seed=seed,
                seed_routes=seed_routes,
                seed_sources=seed_sources,
            ),
            action=lambda prepared: _persist_run(prepared=prepared, source=source, request_key=request_key),
        )
    except Exception as exc:  # noqa: BLE001 - 先记录终态再原样抛出
        request_log.finish(
            record,
            outcome=request_log.outcome_for_exception(exc),
            error_code=getattr(exc, "code", type(exc).__name__),
            message=getattr(exc, "message", str(exc)),
            http_status=int(getattr(exc, "http_status", 400) or 400),
            owned=owns_record,
        )
        raise
    request_log.link(record, search_run_id=response.get("run_id"))
    request_log.finish(
        record,
        outcome=request_log.outcome_from_generation(response),
        error_code="" if response.get("ok") else str(response.get("status", "")),
        detail={
            "replayed": bool(replayed),
            "degraded": False,
            "stop_reason": str(response.get("stop_reason", "")),
            "final_source": "ga",
        },
        response=response,
        owned=owns_record,
    )
    return response, replayed


def _prepare_search(
    *,
    trip: Trip,
    expected_revision: int,
    mode: str,
    params: SearchParams,
    seed: int,
    seed_routes: tuple[tuple[str, ...], ...] = (),
    seed_sources: tuple[str, ...] = (),
    condition: ConditionVersion | None = None,
) -> dict:
    if trip.status == TripStatus.FINISHED:
        raise StateNotAllowed("已结束行程不能生成新方案；历史运行记录仍可查看。")
    if trip.status not in {TripStatus.NOT_STARTED, TripStatus.IN_PROGRESS}:
        raise StateNotAllowed("当前行程状态不支持生成方案。")

    condition = condition if condition is not None else trip.current_condition
    if condition is None:
        raise InvalidInput("请先确认条件，再使用纯 GA 生成方案。")

    # 快照稳定性：准备前后各读一次资料修订号；不一致说明读到了混合快照，必须拒绝。
    revision_before = CatalogState.current()
    search_input, snapshot = compile_search_input(
        trip=trip, condition=condition, mode=mode, seed_routes=seed_routes, seed_sources=seed_sources
    )
    stale_reasons: list[str] = []
    if snapshot.catalog_revision != revision_before:
        stale_reasons.append("公共资料在准备快照期间发生变化（混合快照）")

    result = run_measured_search(search_input, params, seed=seed)
    conflict_messages = ()
    if mode == MODE_INITIAL and result.outcome.status != STATUS_SUCCEEDED:
        from catalog.models import PlaceVersion
        from .conflicts import planning_conflicts
        places = []
        for version in PlaceVersion.objects.filter(pk__in=snapshot.used_versions.values()).select_related("place__dataset"):
            place = version.place
            place.version = version
            places.append(place)
        conflict_messages = planning_conflicts(
            places=places, days=[(search_input.date, search_input.depart_sod, search_input.deadline_sod)],
            required=search_input.must_visit_ids,
            bookings={code: [search_input.date] for code in search_input.reservation_ids},
            budget_cents=search_input.budget_cents,
        )

    revision_after = CatalogState.current()
    if revision_after != snapshot.catalog_revision:
        stale_reasons.append("公共资料在搜索期间发生变化")

    return {
        "trip": trip,
        "mode": mode,
        "condition": condition,
        "snapshot": snapshot,
        "search_input": search_input,
        "result": result,
        "trip_revision": expected_revision,
        "stale_reasons": stale_reasons,
        "conflict_messages": conflict_messages,
    }


def _persist_run(*, prepared: dict, source: str, request_key: str) -> dict:
    trip = prepared["trip"]
    condition = prepared["condition"]
    snapshot = prepared["snapshot"]
    result = prepared["result"]
    outcome = result.outcome
    expected_revision = prepared["trip_revision"]
    best_order = list(outcome.best.route) if outcome.best is not None else []

    with transaction.atomic():
        fresh = (
            Trip.objects.filter(pk=trip.pk)
            .values("revision", "status", "current_condition_id")
            .first()
        )
        if fresh is None:
            raise NotFoundOrForbidden("行程不存在或不属于当前用户。")

        stale_reasons = list(prepared.get("stale_reasons") or [])
        if fresh["revision"] != expected_revision:
            stale_reasons.append("行程修订号已变化（页面已过期）")
        if fresh["current_condition_id"] != condition.pk:
            stale_reasons.append("确认条件已变化")
        if fresh["status"] != trip.status:
            stale_reasons.append("行程状态已变化")
        if CatalogState.current() != snapshot.catalog_revision:
            stale_reasons.append("公共资料已变化")

        common = dict(
            owner=trip.owner,
            trip=trip,
            kind=prepared["mode"],
            source=source,
            condition_version=condition,
            plan_version=trip.adopted_plan,
            trip_revision=expected_revision,
            catalog_revision=snapshot.catalog_revision,
            snapshot_key=outcome.snapshot_key,
            # 本次实际搜索用的完整不可变输入与实际引用的版本
            input_snapshot={
                **input_to_dict(prepared["search_input"]),
                "window_resolutions": snapshot.window_resolutions,
            },
            used_versions=snapshot.used_versions,
            used_legs=snapshot.used_legs,
            params=params_payload(outcome.params),
            seed=outcome.seed,
            algorithm_version=outcome.algorithm_version,
            counts=dict(outcome.counts),
            best_order=best_order,
            first_feasible_submission=outcome.first_feasible_submission,
            history_best_key=list(outcome.history_best_key) if outcome.history_best_key else [],
            generations=[item.as_dict() for item in outcome.generations],
            stop_reason=outcome.stop_reason,
            duration_ms=outcome.duration_ms,
            request_key=request_key,
        )

        if stale_reasons:
            # 失败/过期运行同样保留参数、快照依据、逐代摘要、计数与诊断
            run = SearchRun.objects.create(
                **common,
                status=SearchStatus.FAILED,
                best_result=_best_result_payload(outcome, seed_diagnostics=outcome.seed_diagnostics,
                                                 planning_messages=prepared.get("conflict_messages", ())),
                failure_reason="搜索期间状态变化，已拒绝覆盖新状态：" + "；".join(stale_reasons),
            )
            return {
                "ok": False,
                "run_id": run.pk,
                "status": run.status,
                "stale_reasons": stale_reasons,
                "message": "搜索期间条件、资料或行程状态发生变化，本次结果未采用；运行记录已保留。",
            }

        # 通过则取得写资格（带预期修订号的条件更新），并复查本次结果的真实依赖
        trip.claim_write(expected_revision)
        trip.refresh_from_db()

        problems = calc_adapter.dependency_problems(
            trip=trip,
            used_versions=snapshot.used_versions,
            used_legs=snapshot.used_legs,
            mode=prepared["mode"],
            order=tuple(best_order),
            origin_code=condition.origin.code,
        )
        if problems:
            run = SearchRun.objects.create(
                **common,
                status=SearchStatus.FAILED,
                best_result=_best_result_payload(outcome, seed_diagnostics=outcome.seed_diagnostics),
                failure_reason="提交时发现本次结果依据的资料已变化，已拒绝：" + "；".join(problems),
            )
            return {
                "ok": False,
                "run_id": run.pk,
                "status": run.status,
                "stale_reasons": problems,
                "message": "提交时发现资料依据变化，本次结果未采用；运行记录已保留。",
            }

        status = {
            STATUS_SUCCEEDED: SearchStatus.SUCCEEDED,
            STATUS_NO_FEASIBLE: SearchStatus.NO_FEASIBLE,
            STATUS_FAILED: SearchStatus.FAILED,
        }[outcome.status]

        run = SearchRun.objects.create(
            **common,
            status=status,
            best_result=_best_result_payload(outcome, seed_diagnostics=outcome.seed_diagnostics,
                                             planning_messages=prepared.get("conflict_messages", ())),
            failure_reason=outcome.failure_reason,
        )

        preview = None
        if outcome.status == STATUS_SUCCEEDED:
            preview = _create_preview(
                trip=trip, condition=condition, snapshot=snapshot, run=run, outcome=outcome, order=best_order
            )
            run.preview = preview
            run.save(update_fields=["preview"])

    return {
        "ok": True,
        "run_id": run.pk,
        "status": run.status,
        "stop_reason": run.stop_reason,
        "best_order": run.best_order,
        "preview_id": None if preview is None else preview.pk,
        "counts": run.counts,
        "first_feasible_submission": run.first_feasible_submission,
        "duration_ms": run.duration_ms,
        "trip_revision": trip.revision,
    }


NEXT_STEP_HINTS = {
    "CURRENT_ACTIVITY_NEEDS_FORECAST": "仍有景点在游览且缺预计离开：请先报告预计离开，或报告实际离开与游览结果，再重新生成剩余方案。",
    "RESERVATION_STATEMENT_STALE": "预约陈述绑定的日期与本次条件日期不一致：请重新确认预约后再生成。",
    "CONDITION_DATE_STALE": "行程日期与当前确认条件不一致：请重新确认条件与预约后再生成。",
    "MUST_VISIT_UNMET": "有必去景点尚未完成：请先完成它，或确认是否继续按当前必去要求规划。",
    "MUST_VISIT_NOT_IN_ORDER": "必去景点不在本次路线里：请调整候选或必去要求后重新生成。",
    "CATALOG_DATA_INVALID": "公共资料缺失或不合法：请先在后台修好资料再生成。",
    "CATALOG_NOT_PLANNABLE": "有节点仍是「待核实/不可规划」资料：请先核实票价、时窗、接驳等字段，或从候选中移除该节点。",
    "PLACE_RULES_UNKNOWN": "有节点的预约要求尚未核实：请补齐资料或按本次日期明确确认预约。",
    "REST_PERMISSION_UNKNOWN": "你选作休息点的地点许可未知；请改选起点或资料明确允许的地点。未知不表示场馆禁止休息。",
    "REST_PERMISSION_DENIED": "你选作休息点的地点资料明确不允许安排休息，请改选其他地点。",
    "REST_NODE_OUT_OF_SCOPE": "所选休息地点不在本次候选或预设起点中，请调整条件。",
    "REST_NODE_MISSING": "所选休息地点缺少资料，无法安排休息。",
    "DATE_WINDOW_PENDING": "本次日期的营业时窗或入园截止未能唯一匹配来源；请按该日期重新核实，不能沿用其他日期档。",
    "PLACE_CLOSED_ON_DATE": "有节点在本次行程日期按已登记规则闭馆或停开：请改期或调整顺序。",
}


#: 提示的优先顺序：执行状态类阻断排在最前（它们是用户真正的下一步），
#: 再是资料/条件类，最后是必去要求（往往是被前面的阻断连带导致的）。
NEXT_STEP_PRIORITY = (
    "CURRENT_ACTIVITY_NEEDS_FORECAST",
    "RESERVATION_STATEMENT_STALE",
    "CONDITION_DATE_STALE",
    "CATALOG_NOT_PLANNABLE",
    "PLACE_RULES_UNKNOWN",
    "REST_PERMISSION_UNKNOWN",
    "REST_PERMISSION_DENIED",
    "REST_NODE_OUT_OF_SCOPE",
    "REST_NODE_MISSING",
    "DATE_WINDOW_PENDING",
    "PLACE_CLOSED_ON_DATE",
    "CATALOG_DATA_INVALID",
    "MUST_VISIT_UNMET",
    "MUST_VISIT_NOT_IN_ORDER",
)


def next_step_hints(conflicts) -> list[str]:
    """把结构化冲突翻译成用户可以照做的下一步（按优先顺序去重）。"""

    codes = {str(item.get("code")) for item in conflicts}
    ordered = [code for code in NEXT_STEP_PRIORITY if code in codes]
    ordered += sorted(code for code in codes if code in NEXT_STEP_HINTS and code not in ordered)
    return [NEXT_STEP_HINTS[code] for code in ordered]


def next_step_hint(conflicts) -> str:
    hints = next_step_hints(conflicts)
    return hints[0] if hints else ""


def route_label(order, names: dict) -> str:
    """路线展示：优先景点名称，括号内保留内部编码便于回查。"""

    parts = []
    for code in order or []:
        name = names.get(code)
        parts.append(f"{name}（{code}）" if name else str(code))
    return " → ".join(parts)


def _best_result_payload(outcome, *, seed_diagnostics=(), planning_messages=()) -> dict:
    """最好路线核算结论；无可行解时给出最好诊断，并明确「预算内未发现」。"""

    chosen = outcome.final_verification or outcome.best_evaluation or outcome.best_diagnostic
    payload: dict = {
        "not_found_within_budget": outcome.status != STATUS_SUCCEEDED,
        "seed_diagnostics": [dict(item) for item in seed_diagnostics],
    }
    if chosen is None:
        payload["summary"] = None
        payload["conflicts"] = [{"code": "PLANNING_CONFLICT", "message": message} for message in planning_messages]
        payload["next_steps"] = list(planning_messages) or ["可以调整必去景点、预约日期、每日时间或单人门票预算后重试。"]
        payload["next_step"] = payload["next_steps"][0]
        return payload
    payload["summary"] = chosen.summary()
    conflicts: list[dict] = []
    if chosen.result is not None:
        conflicts = [
            {
                "code": item.code,
                "message": item.message,
                "node_id": item.node_id,
                "source": "calculator",
            }
            for item in chosen.result.conflicts
        ]
        payload["errors"] = [
            {"code": item.code, "message": item.message} for item in chosen.result.errors
        ]
        payload["finish_sod"] = chosen.result.finish_sod
        payload["cumulative_ticket_cents"] = chosen.result.cumulative_ticket_cents
        payload["raw_formally_passed"] = chosen.result.formally_passed
    # 适配层阻断项必须一起展示，否则用户看不到“缺预测”这类真正原因
    seen = {item["code"] for item in conflicts}
    for item in chosen.adapter_conflicts:
        if item.get("code") in seen:
            continue
        conflicts.append(
            {
                "code": item.get("code"),
                "message": item.get("message"),
                "node_id": item.get("node_id"),
                "source": "adapter",
            }
        )
        seen.add(item.get("code"))
    conflicts = [{"code": "PLANNING_CONFLICT", "message": message, "source": "planning"}
                 for message in planning_messages] + conflicts
    payload["conflicts"] = conflicts
    # 最终结论使用合并后的判定，而不是核算器的原始值
    payload["formally_passed"] = bool(chosen.formally_passed)
    payload["next_steps"] = list(planning_messages) or next_step_hints(conflicts)
    if not payload["next_steps"] and outcome.status != STATUS_SUCCEEDED:
        payload["next_steps"] = ["当前景点组合暂未找到可行路线，可以调整必去景点、预约日期、每日时间或单人门票预算后重试。"]
    payload["next_step"] = payload["next_steps"][0] if payload["next_steps"] else ""
    return payload


def _create_preview(
    *, trip: Trip, condition, snapshot, run: SearchRun, outcome, order: list[str]
) -> Preview:
    """复核通过后才创建预览；预览进入既有比较/采用协议，不自动采用。"""

    payload = verified_preview_result(condition=condition, snapshot=snapshot, outcome=outcome)
    preview = Preview.objects.create(
        trip=trip,
        condition_version=condition,
        mode=run.kind,
        order=order,
        trip_revision=trip.revision,
        catalog_revision=snapshot.catalog_revision,
        used_versions=snapshot.used_versions,
        used_legs=snapshot.used_legs,
        result_snapshot=payload,
        is_valid=True,
    )
    trip.invalidate_previews("已有更新的预览")
    Preview.objects.filter(pk=preview.pk).update(is_valid=True, invalid_reason="")
    preview.refresh_from_db()
    return preview


def verified_preview_result(*, condition, snapshot, outcome) -> dict:
    verification = outcome.final_verification
    if verification is None or verification.result is None or not verification.formally_passed:
        raise StateNotAllowed("最终复核未通过，不能生成可采用方案。")
    return calc_adapter.result_to_dict(
        verification.result,
        outcome_bridge_conflicts(outcome),
        snapshot.notes,
        window_resolutions=snapshot.window_resolutions,
        dataset_note=dataset_public_note(condition.origin.dataset),
    )


def outcome_bridge_conflicts(outcome) -> list[dict]:
    """最终复核里由适配层补充的阻断项，合并进预览快照供界面展示。"""

    verification = outcome.final_verification
    if verification is None or verification.result is None:
        return []
    result_codes = {item.code for item in verification.result.conflicts}
    return [
        dict(item)
        for item in getattr(verification, "adapter_conflicts", ())
        if item.get("code") not in result_codes
    ]


# --------------------------------------------------------------------------- #
# 查询
# --------------------------------------------------------------------------- #


def own_search_run(user, trip: Trip, run_id) -> SearchRun:
    run = trip.search_runs.filter(pk=run_id, owner=user).first()
    if run is None:
        raise NotFoundOrForbidden("运行记录不存在或不属于当前用户。")
    return run


def replay_search_run(*, run: SearchRun) -> dict:
    """按持久化的完整输入与原种子/参数重跑一次，并给出可核查的对比。

    只读运行记录里的输入快照，不重读当前条件/资料/执行事实，
    所以原运行之后改变业务数据也不会影响这次重放。
    """

    if not run.has_replay_basis:
        raise InvalidInput("该运行记录没有保存完整搜索输入（历史依据缺失），无法重放。")

    search_input = input_from_dict(run.input_snapshot)
    params = SearchParams(**{key: value for key, value in (run.params or {}).items()}).validated()
    outcome = run_measured_search(search_input, params, seed=run.seed).outcome

    replayed_route = list(outcome.best.route) if outcome.best is not None else []
    original_route = list(run.best_order or [])
    original_counts = dict(run.counts or {})
    counter_keys = ("submissions", "calculations", "cache_hits", "elite_reused", "final_verifications")
    wall_clock = outcome.stop_reason == STOP_WALL_CLOCK

    # 算法版本与确定性口径：旧版本（ga-1.0.0）的选择位随机绑定受 PYTHONHASHSEED 影响，
    # 当年也没记录 hash seed，因此只能做「实际重放对比」，不承诺逐位一致。
    original_version = str(run.algorithm_version or "")
    current_version = ALGORITHM_VERSION
    same_version = original_version == current_version
    exact_claimed = bool(same_version and not wall_clock)

    return {
        "replay_status": outcome.status,
        "replay_stop_reason": outcome.stop_reason,
        "replay_best_order": replayed_route,
        "replay_counts": dict(outcome.counts),
        "replay_duration_ms": outcome.duration_ms,
        "matches_route": replayed_route == original_route,
        "matches_status": outcome.status == run.status,
        "counts_match": {key: outcome.counts.get(key) == original_counts.get(key) for key in counter_keys},
        "wall_clock_triggered": wall_clock,
        "original_algorithm_version": original_version,
        "replay_algorithm_version": current_version,
        "algorithm_version_matches": same_version,
        "exact_reproduction_claimed": exact_claimed,
        "determinism_note": determinism_note(original_version),
        "note": (
            "本次重放先触发了时间上限：路线与计数可能不同，不作为不一致。"
            if wall_clock
            else (
                "耗时可能不同，路线与逐代计数应一致。"
                if same_version
                else "原记录是旧算法版本，本次用当前版本重放：这是**实际重放对比**，"
                "路线/计数差异不当作错误，也不承诺与当年逐位一致。"
            )
        ),
    }


def latest_run(trip: Trip) -> SearchRun | None:
    return trip.search_runs.first()


def run_detail_rows(run: SearchRun) -> list[dict]:
    return run.summary_rows()


__all__ = [
    "DEFAULT_PARAMS",
    "NEXT_STEP_HINTS",
    "next_step_hint",
    "next_step_hints",
    "replay_search_run",
    "route_label",
    "DEV_SEED",
    "SOURCE_DEVELOPMENT",
    "SOURCE_MANUAL",
    "compile_search_input",
    "latest_run",
    "mode_for",
    "own_search_run",
    "parse_params",
    "run_detail_rows",
    "run_genetic_search",
    "searchable_ids",
    "build_request",
    "calculate",
    "PlanMode",
    "PlanKind",
    "PlanVersion",
    "timezone",
]
