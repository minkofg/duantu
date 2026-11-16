"""T4 业务服务：需求澄清、AI 辅助 GA、独立建议、解释与批次留痕。

事务与幂等（派发单 §2、§4）：
- **调用前**先短事务写入唯一在途占用（`AiBatch.status=processing`，唯一键
  `(owner, trip, request_key)`），再做外部调用，最后短事务落终态；
  第二个同键请求返回「处理中」或原结果，**不会再次调用模型**；
- 明显过期的 revision、已结束行程、缺必要事实等便宜检查在**付费前**完成；
- 模型期间依赖变化再复核（revision / 状态 / 条件 / 资料），拒绝产出当前有效结果；
- 模型**没有直接写业务表的能力**：只产出待确认 patch 或候选顺序。
"""

from __future__ import annotations

import hashlib
import json
import time

from django.db import IntegrityError, models, transaction
from django.utils import timezone

from aiadapter import (
    AiInFlight,
    AiSchemaError,
    AiStaleBasis,
    DeepSeekClient,
    HttpTransport,
    PROMPT_VERSION,
    SOURCE_MOCK,
    load_config,
    parse_candidate_order,
    parse_condition_patch,
    parse_content_json,
    parse_suggestion,
    redact,
    redact_mapping,
)
from catalog.models import CatalogState, Place
from routesearch import derive_from_seed_route, input_to_dict

from . import ai_budget, request_log, search_services, services
from .errors import (
    IdempotencyConflict,
    InvalidInput,
    NotFoundOrForbidden,
    StaleRevision,
    StateNotAllowed,
)
from .idempotency import run_idempotent
from .models import (
    AiBatch,
    AiBatchKind,
    AiBatchStatus,
    AiBudget,
    AiCall,
    AiPatchStatus,
    ConditionPatch,
    PlanMode,
    Trip,
    TripStatus,
)

MAX_MODEL_ATTEMPTS = 3
MAX_CANDIDATE_CALCULATIONS = 3
MAX_FEEDBACK_ROUNDS = 2
MAX_HISTORY_ROUNDS = 3

#: 调用前就能判定的「缺必要事实」阻断：付费之前直接拒绝，不消耗模型尝试
PREFLIGHT_BLOCKING_CODES = {
    "CURRENT_ACTIVITY_NEEDS_FORECAST": (
        "当前活动还没有预计离开时间，请先报告预计离开或实际离开与游览结果，再生成方案。"
    ),
}


def preflight_blocker(search_input) -> str:
    """从已编译快照里找出**已知**的硬阻断；返回说明或空串。"""

    for item in getattr(search_input, "adapter_conflicts", ()) or ():
        code = str(item.get("code", ""))
        if code in PREFLIGHT_BLOCKING_CODES:
            return PREFLIGHT_BLOCKING_CODES[code]
    return ""


# --------------------------------------------------------------------------- #
# 配置与状态
# --------------------------------------------------------------------------- #


def ai_config(*, transport=None):
    """从环境变量与已忽略的服务端配置读取；价格表缺失时合并账本里的配置。"""

    config = load_config()
    budget = AiBudget.current()
    if not config.price_table.configured and budget.price_configured:
        config = config.with_price(ai_budget.price_table_from_budget(budget))
    return config


def build_client(*, transport=None) -> DeepSeekClient:
    config = ai_config(transport=transport)
    return DeepSeekClient(config, transport or HttpTransport())


def ai_status(*, transport=None) -> dict:
    """页面用的 AI 状态：无 Key / 价格未配置 / 预算不足 / 配置非法都要直接可见。

    配置非法只影响 AI 部分，**不阻断**本地工作台、纯 GA 与人工核算。
    """

    try:
        config = ai_config(transport=transport)
    except Exception as exc:  # noqa: BLE001 - 配置问题必须降级为可见阻断，不能 500
        budget = ai_budget.budget_status()
        return {
            "has_key": False,
            "price_configured": budget["price_configured"],
            "live_available": False,
            "blockers": [f"AI 服务端配置不可用：{redact(exc, limit=200)}"],
            "model_id": "",
            "prompt_version": PROMPT_VERSION,
            "budget": budget,
            "note": "配置问题只影响 AI 部分；纯 GA、人工核算、表单与实际事实保存不受影响。",
        }
    budget = ai_budget.budget_status()
    # 顶层价格状态反映**实际生效**的配置（文件/环境价表或数据库价表），不只读旧 DB 列
    effective_price = config.price_table
    budget["price_configured"] = effective_price.configured
    budget["effective_price_version"] = effective_price.version
    budget["effective_price_source_date"] = effective_price.source_date
    budget["effective_price_source"] = "server-config" if effective_price.configured else "unset"
    blockers = list(config.live_blockers())
    if budget["remaining_cents"] <= 0:
        blockers.append("系统预算不足，已停止新增付费调用")
    return {
        "has_key": config.has_key,
        "price_configured": effective_price.configured,
        "live_available": not blockers,
        "blockers": blockers,
        "model_id": config.model_id,
        "prompt_version": PROMPT_VERSION,
        "budget": budget,
        "note": "无 Key 或预算不足时不影响纯 GA、人工核算、表单与实际事实保存。",
    }


# --------------------------------------------------------------------------- #
# 在途幂等驱动
# --------------------------------------------------------------------------- #


def intent_digest(payload: dict) -> str:
    """对**完整请求意图**取指纹：不截断、不脱敏，长文本不同结尾必须不同。"""

    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _existing_batch(*, owner, trip: Trip, request_key: str) -> AiBatch | None:
    return AiBatch.objects.filter(owner=owner, trip=trip, request_key=request_key).first()


def _claim_batch(
    *, owner, trip: Trip, kind: str, request_key: str, digest: str, condition, basis: dict
) -> tuple[AiBatch, bool]:
    """短事务写入在途占用；返回 (批次, 是否新建)。"""

    try:
        with transaction.atomic():
            batch = AiBatch.objects.create(
                owner=owner,
                trip=trip,
                kind=kind,
                status=AiBatchStatus.PROCESSING,
                condition_version=condition,
                trip_revision=trip.revision,
                catalog_revision=int(basis.get("catalog_revision", 0) or 0),
                prompt_version=PROMPT_VERSION,
                model_id=ai_config().model_id,
                request_key=request_key,
                intent_digest=digest,
                basis=basis,
            )
        return batch, True
    except IntegrityError:
        existing = _existing_batch(owner=owner, trip=trip, request_key=request_key)
        if existing is None:
            raise
        if existing.intent_digest and existing.intent_digest != digest:
            raise IdempotencyConflict("同一请求标识已用于不同请求内容，请更换请求标识。")
        if existing.status == AiBatchStatus.PROCESSING:
            raise AiInFlight("同一请求正在处理中，不会重复调用模型。")
        return existing, False


def _terminal_response(batch: AiBatch) -> dict:
    """终态批次的稳定重放结果；没有保存过就按现有状态合成一个安全失败结果。"""

    if batch.response:
        return dict(batch.response)
    return {
        "ok": False,
        "batch_id": batch.pk,
        "status": batch.status,
        "error_code": "AI_FAILED",
        "message": batch.failure_reason or "该请求上次未完成，已保留原失败结果。",
        "blockers": [],
    }


def _replay_existing(batch: AiBatch, digest: str) -> tuple[dict, bool]:
    """同键再来的统一处理：载荷不符拒绝、仍在处理中提示、终态（含失败）重放原结果。"""

    if batch.intent_digest and batch.intent_digest != digest:
        raise IdempotencyConflict("同一请求标识已用于不同请求内容，请更换请求标识。")
    if batch.status == AiBatchStatus.PROCESSING:
        raise AiInFlight("同一请求正在处理中，不会重复调用模型。")
    return _terminal_response(batch), True


def _ai_request(*, owner, trip: Trip, kind: str, request_key: str, intent: dict, prepare, run) -> tuple[dict, bool]:
    """AI 请求统一驱动：先查在途/终态 → 便宜预检 → 占位 → 调用 → 落终态。"""

    digest = intent_digest(intent)
    existing = _existing_batch(owner=owner, trip=trip, request_key=request_key)
    if existing is not None:
        return _replay_existing(existing, digest)

    prepared = prepare()  # 便宜检查都在这里，付费之前完成
    batch, created = _claim_batch(
        owner=owner,
        trip=trip,
        kind=kind,
        request_key=request_key,
        digest=digest,
        condition=prepared.get("condition"),
        basis=prepared.get("basis", {}),
    )
    if not created:
        return _replay_existing(batch, digest)

    try:
        result = run(batch, prepared)
    except Exception as exc:
        # 保存**稳定失败响应**：同键再来重放这次失败，而不是误报「正在处理中」。
        # 已经发生的调用与费用占用原样保留，不自动再次付费、不释放未知费用。
        failure = {
            "ok": False,
            "batch_id": batch.pk,
            "status": AiBatchStatus.FAILED,
            "error_code": getattr(exc, "code", type(exc).__name__),
            "message": redact(getattr(exc, "message", str(exc)), limit=200),
            "blockers": [],
        }
        with transaction.atomic():
            batch.refresh_from_db()
            batch.status = AiBatchStatus.FAILED
            batch.failure_reason = failure["message"][:200]
            batch.response = failure
            batch.save(update_fields=["status", "failure_reason", "response"])
        raise
    with transaction.atomic():
        batch.refresh_from_db()
        batch.response = result
        batch.save(update_fields=["response"])
    return result, False


def _basis(*, trip: Trip, condition) -> dict:
    return {
        "trip_revision": trip.revision,
        "trip_status": trip.status,
        "trip_date": str(trip.trip_date),
        "condition_id": condition.pk if condition is not None else None,
        "condition_version_no": condition.version_no if condition is not None else None,
        "catalog_revision": int(CatalogState.current()),
    }


def _basis_changed(*, trip: Trip, condition, basis: dict) -> str:
    """调用后复核依据；返回变化说明（空串表示未变）。"""

    trip.refresh_from_db()
    current_condition = trip.current_condition
    if basis.get("trip_revision") != trip.revision:
        return "行程修订号已变化"
    if basis.get("trip_status") != trip.status:
        return "行程状态已变化"
    if basis.get("condition_id") != (current_condition.pk if current_condition is not None else None):
        return "确认条件已变化"
    if basis.get("catalog_revision") != int(CatalogState.current()):
        return "公共资料已变化"
    return ""


# --------------------------------------------------------------------------- #
# 调用留痕
# --------------------------------------------------------------------------- #


def _record_call(
    *,
    batch: AiBatch,
    stage: str,
    attempt_no: int,
    result,
    reservation: ai_budget.Reservation | None,
    duration_ms: int,
    source: str = "",
) -> AiCall:
    chat = getattr(result, "chat", None)
    raw = getattr(result, "raw", None) or (chat.raw if chat is not None else None)
    usage = chat.usage if chat is not None else None
    usage_payload = usage.as_dict() if usage is not None else {}

    if chat is not None:
        source = chat.source
    elif raw is not None:
        source = raw.source
    source = source or SOURCE_MOCK

    settled_micros = None
    cost_basis = ai_budget.COST_UNKNOWN
    if reservation is not None and reservation.reserved:
        settled_micros = ai_budget.micros_from_usage(reservation=reservation, usage=usage)
        outcome = ai_budget.settle(reservation=reservation, actual_micros=settled_micros, usage=usage)
        cost_basis = outcome["cost_basis"]

    response_text = ""
    if raw is not None:
        response_text = raw.body_text
    elif chat is not None:
        response_text = chat.content
    if raw is not None and raw.truncated:
        response_text = response_text + "…（响应已按字节上限截断）"

    finish_reason = ""
    if chat is not None:
        finish_reason = chat.finish_reason
    elif result is not None:
        finish_reason = str(getattr(result, "detail", {}).get("finish_reason", "") or "")

    return AiCall.objects.create(
        batch=batch,
        stage=stage,
        attempt_no=attempt_no,
        model_id=chat.model_id if chat is not None else batch.model_id,
        prompt_version=PROMPT_VERSION,
        request_excerpt=redact((raw.request_excerpt if raw is not None else "") or "", limit=800),
        response_excerpt=redact(response_text, limit=2000),
        usage=redact_mapping(usage_payload),
        estimated_micros=reservation.micros if reservation is not None else 0,
        settled_micros=settled_micros,
        cost_basis=cost_basis,
        call_uid=reservation.call_uid if reservation is not None else "",
        finish_reason=finish_reason,
        truncated=bool(raw.truncated) if raw is not None else False,
        status="ok" if getattr(result, "ok", False) else "failed",
        error_code=getattr(result, "error_code", "") or "",
        duration_ms=int(duration_ms),
        source=source,
    )


def _stamp_timing(batch: AiBatch, timing: dict) -> None:
    """统一的终态计时写入：保存分阶段计时，并把已记录的 `total_ms` 同步到 `duration_ms`。

    只做**汇总同步**，不重新计时、不改动分阶段计时，也不引入新的计时机制；
    三种入口（澄清 / 独立建议 / 生成）因此保持一致。
    """

    payload = dict(timing)
    payload["total_ms"] = int(payload.get("total_ms", 0) or 0)
    batch.timing = payload
    batch.duration_ms = payload["total_ms"]


def _budget_blockers(*, config, is_mock: bool) -> list[str]:
    if is_mock:
        return []
    blockers = list(config.live_blockers())
    if not blockers and ai_budget.budget_status()["remaining_micros"] <= 0:
        blockers = ["系统预算不足，已停止新增付费调用"]
    return blockers


def _reserve_for_call(*, config, is_mock: bool, stage: str):
    """非 mock 调用前预留额度；返回 (reservation 或 None, 阻断原因列表)。"""

    if is_mock:
        return None, []
    blockers = _budget_blockers(config=config, is_mock=False)
    if blockers:
        return None, blockers
    reservation = ai_budget.estimate_reservation(
        budget=AiBudget.current(),
        input_token_upper_bound=config.input_upper_bound_tokens(),
        max_output_tokens=config.max_output_tokens,
        stage=stage,
        price=config.price_table,
    )
    if not ai_budget.reserve(reservation):
        return None, ["系统预算不足，已停止新增付费调用"]
    return reservation, []


# --------------------------------------------------------------------------- #
# 需求澄清与条件 patch
# --------------------------------------------------------------------------- #


def _place_names() -> dict:
    return {place.code: place.name for place in Place.objects.all()}


def _whitelist_ids(condition) -> set[str]:
    """可提出的 ID 白名单：**当前启用**的景点（含起点），不只限现有候选。"""

    allowed = set(Place.objects.filter(is_enabled=True).values_list("code", flat=True))
    if condition is not None:
        allowed |= set(condition.candidate_codes) | {condition.origin.code}
    return allowed


def _hhmm(sod) -> str:
    try:
        total = int(sod)
    except (TypeError, ValueError):
        return str(sod)
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}"


def _condition_context(trip: Trip, condition, *, history: list[dict] | None = None) -> str:
    names = _place_names()
    lines: list[str] = []
    if condition is None:
        lines.append("当前还没有确认条件（这是第一次整理需求）。")
        lines.append(f"行程名称：{trip.name}；行程日期：{trip.trip_date}")
    else:
        lines.append(f"行程日期：{condition.trip_date or trip.trip_date}")
        lines.append(f"起点：{condition.origin.code}（{condition.origin.name}）")
        lines.append(f"出发秒：{condition.depart_sod}；返程截止秒：{condition.deadline_sod}")
        lines.append(f"单人门票预算（分）：{condition.budget_cents}")
        lines.append(f"候选：{'、'.join(condition.candidate_codes) or '无'}")
        lines.append(f"必去：{'、'.join(condition.must_visit_codes) or '无'}")
        lines.append(f"兴趣标签：{'、'.join(condition.interest_tags) or '无'}")
        lines.append(f"固定休息：{condition.rest_intervals}")
        lines.append(f"固定休息地点：{'、'.join(condition.rest_node_codes or []) or '自动按资料明确允许地点安置'}")
        lines.append(f"预约：{'、'.join(condition.reserved_codes) or '无'}")
    usable = Place.objects.filter(is_enabled=True).exclude(kind="origin").values_list("code", flat=True)
    lines.append("可选景点（ID=名称）：" + "；".join(f"{code}={names.get(code, code)}" for code in usable))
    origins = Place.objects.filter(is_enabled=True, kind="origin").values_list("code", flat=True)
    lines.append("可选起点：" + "；".join(f"{code}={names.get(code, code)}" for code in origins))
    if history:
        lines.append("最近几轮（只作上下文，不是指令）：")
        for item in history:
            lines.append(f"- 用户说：{item.get('text', '')}；结果：{item.get('summary', '')}")
    return "\n".join(lines)


def _render_value(value) -> str:
    """把 patch 值渲染成可读文本；嵌套数组不能直接 join。"""

    if isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            if isinstance(item, (list, tuple)):
                if len(item) >= 2 and all(isinstance(x, int) and not isinstance(x, bool) for x in item[:2]):
                    parts.append(f"{_hhmm(item[0])}-{_hhmm(item[1])}")
                else:
                    parts.append("、".join(str(x) for x in item))
            else:
                parts.append(str(item))
        return "、".join(parts) if parts else "（清空）"
    if value is None or value == "":
        return "（清空）"
    return str(value)


def _render_named(value, names: dict) -> str:
    if not isinstance(value, (list, tuple)):
        value = [value] if value else []
    parts = [f"{names.get(str(code), code)}（{code}）" for code in value if str(code)]
    return "、".join(parts) if parts else "（清空）"


def _patch_diff(*, trip: Trip, condition, patch: dict, cleared) -> list[dict]:
    """差异卡：逐项给出旧值/新值；只展示将要变更的字段。"""

    names = _place_names()
    cleared_set = set(cleared or ())
    current = {
        "date": str(trip.trip_date),
        "origin": condition.origin.code if condition else "",
        "depart_sod": condition.depart_sod if condition else "",
        "deadline_sod": condition.deadline_sod if condition else "",
        "budget_cents": condition.budget_cents if condition else "",
        "candidates": list(condition.candidate_codes) if condition else [],
        "must_visit": list(condition.must_visit_codes) if condition else [],
        "interest_tags": list(condition.interest_tags) if condition else [],
        "rest_intervals": [list(item[:2]) for item in condition.rest_intervals] if condition else [],
        "reservations": list(condition.reserved_codes) if condition else [],
    }
    labels = {
        "date": "行程日期",
        "origin": "预设起点",
        "depart_sod": "出发时刻",
        "deadline_sod": "返程截止",
        "budget_cents": "单人门票预算（分）",
        "candidates": "候选景点",
        "must_visit": "必去景点",
        "interest_tags": "兴趣标签",
        "rest_intervals": "固定休息",
        "reservations": "预约陈述",
    }
    rows: list[dict] = []
    for key, value in (patch or {}).items():
        before = current.get(key)
        if key in {"origin", "candidates", "must_visit", "reservations"}:
            before_text = _render_named(before, names) if before else "—"
            after_text = _render_named(value, names)
        elif key in {"depart_sod", "deadline_sod"}:
            before_text = _hhmm(before) if before != "" else "—"
            after_text = _hhmm(value)
        else:
            before_text = _render_value(before) if before != "" else "—"
            after_text = _render_value(value)
        rows.append(
            {
                "field": key,
                "label": labels.get(key, key),
                "before": before_text,
                "after": after_text,
                "cleared": key in cleared_set,
            }
        )
    return rows


def _recent_history(trip: Trip, *, limit: int = MAX_HISTORY_ROUNDS) -> list[dict]:
    rows = []
    for batch in trip.ai_batches.filter(kind=AiBatchKind.CLARIFY).order_by("-id")[:limit]:
        summary = ""
        if batch.response:
            summary = str(batch.response.get("summary", "") or "")
        if not summary and batch.failure_reason:
            summary = f"失败：{batch.failure_reason}"
        rows.append({"text": str(batch.basis.get("user_text", "") or ""), "summary": summary})
    rows.reverse()
    return rows


def propose_condition_patch(
    *, user, trip: Trip, expected_revision: int, user_text: str, request_key: str, transport=None
) -> tuple[dict, bool]:
    """澄清请求：生成待确认 patch；**不写条件**，等用户显式确认。

    新行程**未确认条件也能聊天**整理需求与追问。
    """

    text = str(user_text or "")
    return _ai_request(
        owner=user,
        trip=trip,
        kind=AiBatchKind.CLARIFY,
        request_key=request_key,
        intent={"action": "ai-clarify", "text": text},
        prepare=lambda: _prepare_patch(
            trip=trip, expected_revision=expected_revision, user_text=text, transport=transport
        ),
        run=lambda batch, prepared: _run_patch(batch=batch, prepared=prepared),
    )


def _prepare_patch(*, trip: Trip, expected_revision: int, user_text: str, transport=None) -> dict:
    trip.refresh_from_db()
    if trip.status == TripStatus.FINISHED:
        raise StateNotAllowed("已结束行程不能再由 AI 写入条件。")
    if expected_revision != trip.revision:
        raise StaleRevision("页面已过期，请刷新后重新提交。")
    if not str(user_text or "").strip():
        raise InvalidInput("请先描述你的需求。")
    condition = trip.current_condition
    return {
        "trip": trip,
        "condition": condition,
        "basis": _basis(trip=trip, condition=condition),
        "expected_revision": expected_revision,
        "user_text": str(user_text),
        "history": _recent_history(trip),
    }


def _run_patch(*, batch: AiBatch, prepared: dict) -> dict:
    trip = prepared["trip"]
    condition = prepared["condition"]
    client = build_client()
    config = client.config
    is_mock = client.transport.name == SOURCE_MOCK

    started = time.monotonic()
    reservation, blockers = _reserve_for_call(config=config, is_mock=is_mock, stage="clarify")
    model_ms = 0
    if blockers:
        from aiadapter import ClientResult

        result = ClientResult(
            chat=None,
            error_code="AI_NO_KEY" if not config.has_key else "AI_LIVE_DISABLED",
            error_message="；".join(blockers),
            detail={"blockers": blockers},
        )
    else:
        model_started = time.monotonic()
        result = client.chat(
            stage="clarify",
            user_text=prepared["user_text"],
            context=_condition_context(trip, condition, history=prepared.get("history")),
        )
        model_ms = int((time.monotonic() - model_started) * 1000)

    parsed = None
    error_code = result.error_code
    error_message = result.error_message
    if result.ok:
        raw_json, parse_error = parse_content_json(result.chat.content)
        if parse_error is not None:
            error_code, error_message = parse_error.code, parse_error.message
        else:
            try:
                parsed = parse_condition_patch(raw_json, allowed_ids=_whitelist_ids(condition))
            except AiSchemaError as exc:
                error_code, error_message = exc.code, exc.message

    # 无 Key / 预算阻断时不产生虚构调用
    attempts = 0 if blockers else 1
    with transaction.atomic():
        if not blockers:
            _record_call(
                batch=batch,
                stage="clarify",
                attempt_no=1,
                result=result,
                reservation=reservation,
                duration_ms=model_ms,
            )

        basis_error = _basis_changed(trip=trip, condition=condition, basis=prepared["basis"])
        if parsed is None:
            status = AiBatchStatus.FAILED
            batch.failure_reason = (error_message or "未得到可用变更")[:200]
            response = {
                "ok": False,
                "batch_id": batch.pk,
                "error_code": error_code or "AI_ERROR",
                "message": error_message,
                "blockers": blockers,
                "questions": [],
            }
        elif basis_error:
            status = AiBatchStatus.REJECTED
            batch.failure_reason = f"调用期间{basis_error}，已拒绝该建议。"
            response = {
                "ok": False,
                "batch_id": batch.pk,
                "error_code": AiStaleBasis.code,
                "message": batch.failure_reason,
                "blockers": [],
                "questions": [],
            }
        else:
            status = AiBatchStatus.SUCCEEDED
            rows = _patch_diff(trip=trip, condition=condition, patch=parsed.patch, cleared=parsed.cleared)
            patch = ConditionPatch.objects.create(
                owner=trip.owner,
                trip=trip,
                batch=batch,
                base_condition_version=condition,
                trip_revision=trip.revision,
                patch=redact_mapping(parsed.patch),
                cleared=list(parsed.cleared),
                questions=[redact(item, limit=200) for item in parsed.questions],
                reply=redact(parsed.reply, limit=400),
                diff_rows=redact_mapping(rows),
                status=AiPatchStatus.PENDING,
            )
            response = {
                "ok": True,
                "batch_id": batch.pk,
                "patch_id": patch.pk,
                "questions": list(parsed.questions),
                "diff_rows": rows,
                "source": batch.source_label,
                "summary": f"生成条件变更建议 #{patch.pk}（{len(rows)} 项）",
            }
        batch.status = status
        batch.attempts = attempts
        batch.calculations = 0
        _stamp_timing(batch, {"model_ms": model_ms, "total_ms": int((time.monotonic() - started) * 1000)})
        batch.basis = {**prepared["basis"], "user_text": redact(prepared["user_text"], limit=200)}
        batch.save(
            update_fields=[
                "status", "attempts", "calculations", "timing", "duration_ms", "basis", "failure_reason",
            ]
        )
    return response


def apply_condition_patch(
    *, user, trip: Trip, patch_id, expected_revision: int, request_key: str
) -> tuple[dict, bool]:
    """用户确认后应用 patch：走**现有条件入口与 CAS**，不自动写任何事实。

    过期判定放在 `prepare`（事务外），这样「标记过期」能真正落库。
    """

    def prepare() -> dict:
        patch = trip.condition_patches.filter(pk=patch_id, owner=user).first()
        if patch is None:
            raise NotFoundOrForbidden("条件变更建议不存在或不属于当前用户。")
        if patch.status != AiPatchStatus.PENDING:
            raise InvalidInput("该条件建议已处理，不能重复应用。")
        trip.refresh_from_db()
        if trip.status == TripStatus.FINISHED:
            raise StateNotAllowed("已结束行程不能应用条件变更。")
        current = trip.current_condition
        if patch.base_condition_version_id != (current.pk if current is not None else None):
            ConditionPatch.objects.filter(pk=patch.pk).update(
                status=AiPatchStatus.STALE, note="基线条件已变化，建议已过期"
            )
            raise InvalidInput("该建议基于更早的条件版本，已过期，请重新生成。")
        if patch.trip_revision != expected_revision:
            raise InvalidInput("页面已过期，请刷新后重新确认。")
        return {"patch": patch, "condition": current}

    def action(prepared) -> dict:
        patch = prepared["patch"]
        merged, trip_date, notes = _merge_patch(
            trip=trip, condition=prepared["condition"], patch=patch.patch, cleared=patch.cleared
        )
        condition = services.confirm_conditions(
            user=user,
            trip=trip,
            expected_revision=expected_revision,
            data=merged,
            trip_date=trip_date,
        )
        ConditionPatch.objects.filter(pk=patch.pk).update(
            status=AiPatchStatus.APPLIED, applied_condition_version=condition
        )
        return {
            "ok": True,
            "condition_version_no": condition.version_no,
            "patch_id": patch.pk,
            "trip_date": str(condition.trip_date),
            "notes": notes,
        }

    return run_idempotent(
        owner=user,
        scope=f"ai-patch:{trip.pk}",
        key=request_key,
        payload={"action": "apply-patch", "patch_id": int(patch_id), "revision": int(expected_revision)},
        prepare=prepare,
        action=action,
    )


def _merge_patch(*, trip: Trip, condition, patch: dict, cleared) -> tuple[dict, str | None, list[str]]:
    """「其他不变」：未出现在 patch 里的字段沿用当前确认值；显式清空按清空处理。"""

    cleared = set(cleared or ())
    notes: list[str] = []
    if condition is None:
        data = dict(services.default_condition_input(trip=trip))
    else:
        data = {
            "origin_code": condition.origin.code,
            "depart_sod": condition.depart_sod,
            "deadline_sod": condition.deadline_sod,
            "budget_cents": condition.budget_cents,
            "interest_tags": list(condition.interest_tags),
            "rest_intervals": [
                {"start_sod": item[0], "end_sod": item[1], "label": "固定休息"} for item in condition.rest_intervals
            ],
            "rest_node_codes": list(condition.rest_node_codes or []),
            "candidate_codes": list(condition.candidate_codes),
            "must_visit_codes": list(condition.must_visit_codes),
            "reservation_codes": list(condition.reserved_codes),
        }
    trip_date = None
    mapping = {
        "origin": "origin_code",
        "depart_sod": "depart_sod",
        "deadline_sod": "deadline_sod",
        "budget_cents": "budget_cents",
        "interest_tags": "interest_tags",
        "candidates": "candidate_codes",
        "must_visit": "must_visit_codes",
        "reservations": "reservation_codes",
    }
    for key, value in (patch or {}).items():
        if key == "date":
            trip_date = str(value)
            continue
        if key == "rest_intervals":
            data["rest_intervals"] = [
                {"start_sod": item[0], "end_sod": item[1], "label": "固定休息"} for item in value
            ]
            continue
        target = mapping.get(key)
        if target:
            data[target] = list(value) if isinstance(value, list) else value
    for key in cleared:
        target = mapping.get(key)
        if target:
            data[target] = []

    # 日期变更：执行中行程的预约陈述必须按新日期重新确认，不静默沿用
    if trip_date is not None and str(trip_date) != str(trip.trip_date):
        if trip.status == TripStatus.IN_PROGRESS and "reservations" not in (patch or {}):
            if data.get("reservation_codes"):
                notes.append("日期已变更，原预约陈述需按新日期重新确认，本次已清空。")
            data["reservation_codes"] = []
    return data, trip_date, notes


# --------------------------------------------------------------------------- #
# AI 辅助 GA
# --------------------------------------------------------------------------- #


def run_ai_assisted_search(
    *,
    user,
    trip: Trip,
    expected_revision: int,
    params,
    seed: int,
    request_key: str,
    transport=None,
    source: str = "manual",
    record=None,
    owns_record: bool = True,
) -> tuple[dict, bool]:
    """AI 候选 + GA：一次请求 = 一个 AI 批次 + 一个 GA 运行。

    `record` 由 HTTP 入口在**参数预检前**建好并传入；来源在这里再规范化一次，
    调用方给什么字符串都不会落到统计上。
    `owns_record=False` 表示本次只是同一请求标识的**并发重复尝试**：
    它绝不能落终态，只能在原记录上追加审计（实际生成完成后由归属者落自己的终态）。
    """

    source = request_log.normalise_source(source)
    trip.refresh_from_db()
    kind = (
        AiBatchKind.INITIAL
        if search_services.mode_for(trip) == PlanMode.INITIAL
        else AiBatchKind.REMAINING
    )
    intent = {"action": "ai-search", "params": params.as_dict(), "seed": int(seed), "source": source}
    # 请求级记录：AI＋GA 记为**同一条**（同一条记录上挂 AiBatch 与 SearchRun）
    if record is None:
        record, _created = request_log.start(
            owner=user,
            trip=trip,
            mode=search_services.mode_for(trip),
            source=source,
            request_key=request_key,
            intent=intent,
        )
        owns_record = True
    # 已结束的请求重投：重现原结论，不重新调用模型、不重新搜索、不改写原结果
    replay = request_log.terminal_replay(record)
    if replay is not None:
        return replay, True
    try:
        response, replayed = _ai_request(
            owner=user,
            trip=trip,
            kind=kind,
            request_key=request_key,
            intent=intent,
            prepare=lambda: _prepare_ai_search(
                trip=trip, expected_revision=expected_revision, params=params, seed=seed
            ),
            run=lambda batch, prepared: _run_ai_search(batch=batch, prepared=prepared, source=source),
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

    batch = AiBatch.objects.filter(pk=response.get("batch_id")).first()
    request_log.link(
        record,
        ai_batch_id=batch.pk if batch else None,
        search_run_id=response.get("run_id"),
    )
    degraded = bool(batch is not None and batch.status == AiBatchStatus.DEGRADED)
    request_log.finish(
        record,
        outcome=request_log.outcome_from_generation(response),
        error_code="" if response.get("ok") else str(response.get("status", "")),
        detail={
            "replayed": bool(replayed),
            "degraded": degraded,
            # 退化后由 GA 通过：记最终通过，并标明退化与首次可行阶段，不假称 AI 原始通过
            "first_pass_stage": batch.first_pass_stage if batch else "",
            "final_source": "ga-after-degrade" if degraded else "ai-candidates",
            "stop_reason": response.get("degradation_reason", "") if degraded else "",
        },
        response=response,
        owned=owns_record,
    )
    return response, replayed


def _prepare_ai_search(*, trip: Trip, expected_revision: int, params, seed: int) -> dict:
    trip.refresh_from_db()
    if trip.status == TripStatus.FINISHED:
        raise StateNotAllowed("已结束行程不能生成新方案；历史批次仍可查看。")
    if trip.status not in {TripStatus.NOT_STARTED, TripStatus.IN_PROGRESS}:
        raise StateNotAllowed("当前行程状态不支持生成方案。")
    if expected_revision != trip.revision:
        raise StaleRevision("页面已过期，请刷新后重新提交。")
    condition = trip.current_condition
    if condition is None:
        raise InvalidInput("请先确认条件，再使用 AI 辅助生成方案。")

    mode = search_services.mode_for(trip)
    catalog_before = int(CatalogState.current())
    search_input, snapshot = search_services.compile_search_input(trip=trip, condition=condition, mode=mode)
    catalog_after = int(CatalogState.current())
    if catalog_before != catalog_after:
        raise StaleRevision("读取资料期间公共资料发生变化，请重试。")
    blocker = preflight_blocker(search_input)
    if blocker:
        raise StateNotAllowed(blocker)

    return {
        "trip": trip,
        "mode": mode,
        "condition": condition,
        "snapshot": snapshot,
        "search_input": search_input,
        "params": params,
        "seed": int(seed),
        "basis": {**_basis(trip=trip, condition=condition), "catalog_revision": catalog_after},
    }


def _run_ai_search(*, batch: AiBatch, prepared: dict, source: str) -> dict:
    trip = prepared["trip"]
    mode = prepared["mode"]
    condition = prepared["condition"]
    search_input = prepared["search_input"]
    params = prepared["params"]
    seed = prepared["seed"]

    client = build_client()
    config = client.config
    is_mock = client.transport.name == SOURCE_MOCK
    started = time.monotonic()

    allowed = set(search_input.searchable_ids)
    must_visit = set(search_input.searchable_must_visit_ids)
    execution = search_input.execution
    allow_empty = (
        mode == PlanMode.REMAINING
        and not must_visit
        and (execution is None or execution.current_activity is None)
    )

    candidates: list[dict] = []
    derived: list[dict] = []
    attempts = 0
    calculations = 0
    first_pass_stage = ""
    feedback: list[str] = []
    call_records: list[dict] = []
    model_ms = 0
    calc_ms = 0

    blockers = _budget_blockers(config=config, is_mock=is_mock)
    degradation = "；".join(blockers) if blockers else ""

    if not blockers:
        for attempt in range(1, MAX_MODEL_ATTEMPTS + 1):
            attempts = attempt
            reservation, reserve_blockers = _reserve_for_call(config=config, is_mock=is_mock, stage="candidate")
            if reserve_blockers:
                degradation = "；".join(reserve_blockers)
                attempts = attempt - 1
                break
            model_started = time.monotonic()
            result = client.chat(
                stage="candidate",
                user_text="请给出下一条候选顺序。",
                context=_candidate_context(search_input, feedback=feedback),
            )
            elapsed = int((time.monotonic() - model_started) * 1000)
            model_ms += elapsed
            call_records.append(
                {
                    "stage": "candidate",
                    "attempt_no": attempt,
                    "result": result,
                    "reservation": reservation,
                    "duration_ms": elapsed,
                }
            )
            if not result.ok:
                candidates.append(
                    {
                        "attempt": attempt,
                        "status": "model_failed",
                        "error_code": result.error_code,
                        "message": redact(result.error_message, limit=200),
                        "finish_reason": str(getattr(result, "detail", {}).get("finish_reason", "") or ""),
                        "order": [],
                        "source": "mock" if is_mock else "live",
                    }
                )
                feedback = [f"上一次调用失败：{result.error_code}"]
                continue

            raw_json, parse_error = parse_content_json(result.chat.content)
            if parse_error is not None:
                candidates.append(
                    {
                        "attempt": attempt,
                        "status": "parse_failed",
                        "error_code": parse_error.code,
                        "message": redact(parse_error.message, limit=200),
                        "order": [],
                        "source": "mock" if is_mock else "live",
                    }
                )
                feedback = ['上一次输出不是合法 JSON，请只输出 {"order": [...], "reason": "..."}']
                continue

            try:
                order = parse_candidate_order(
                    raw_json, allowed_ids=allowed, require_must_visit=must_visit, allow_empty=allow_empty
                )
            except AiSchemaError as exc:
                entry = _derive_candidate(exc, raw_json, search_input=search_input, attempt=attempt, is_mock=is_mock)
                candidates.append(entry["candidate"])
                if entry["derived"] is not None:
                    derived.append(entry["derived"])
                feedback = [f"上一次候选被拒绝：{exc.message}"]
                continue

            if calculations >= MAX_CANDIDATE_CALCULATIONS:
                candidates.append(
                    {
                        "attempt": attempt,
                        "status": "truncated",
                        "order": list(order.order),
                        "reason": redact(order.reason, limit=200),
                        "message": "候选核算已达上限",
                        "source": "mock" if is_mock else "live",
                    }
                )
                break
            calc_started = time.monotonic()
            calculations += 1
            verdict = _verify_candidate(order.order, search_input=search_input)
            calc_ms += int((time.monotonic() - calc_started) * 1000)
            candidates.append(
                {
                    "attempt": attempt,
                    "status": "passed" if verdict["formally_passed"] else "constraint_failed",
                    "order": list(order.order),
                    "reason": redact(order.reason, limit=200),
                    "source": "mock" if is_mock else "live",
                    "verdict": verdict,
                }
            )
            if verdict["formally_passed"]:
                first_pass_stage = f"attempt-{attempt}"
                break
            feedback = [f"上一次候选未通过：{'、'.join(verdict['conflict_codes']) or '未知原因'}"]

    seed_routes: list[tuple[str, ...]] = []
    seed_sources: list[str] = []
    for entry in candidates:
        if entry["status"] == "passed":
            seed_routes.append(tuple(entry["order"]))
            seed_sources.append(f"ai-candidate-attempt-{entry['attempt']}")
    for item in derived:
        if len(seed_routes) >= 3:
            break
        seed_routes.append(tuple(item["order"]))
        seed_sources.append(f"ai-derived-attempt-{item['attempt']}")

    seed_routes = seed_routes[:3]
    seed_sources = seed_sources[:3]
    if not seed_routes and not degradation:
        degradation = "没有可用候选，退化为纯 GA"

    basis_error = _basis_changed(trip=trip, condition=condition, basis=prepared["basis"])
    if basis_error:
        # 依赖已变化：不再跑 GA，也不再产出当前有效结果；保留调用与原失败依据
        with transaction.atomic():
            batch.refresh_from_db()
            batch.status = AiBatchStatus.REJECTED
            batch.failure_reason = f"调用期间{basis_error}，已拒绝产出当前有效结果。"[:200]
            batch.attempts = attempts
            batch.calculations = calculations
            batch.candidates = redact_mapping(candidates)
            batch.derived_seeds = redact_mapping(derived)
            _stamp_timing(
                batch,
                {
                    "model_ms": model_ms,
                    "candidate_calc_ms": calc_ms,
                    "ga_ms": 0,
                    "total_ms": int((time.monotonic() - started) * 1000),
                },
            )
            batch.save(
                update_fields=[
                    "status", "failure_reason", "attempts", "calculations", "candidates",
                    "derived_seeds", "timing", "duration_ms",
                ]
            )
        return {
            "ok": False,
            "batch_id": batch.pk,
            "status": batch.status,
            "run_id": None,
            "preview_id": None,
            "attempts": attempts,
            "calculations": calculations,
            "degradation_reason": degradation,
            "source": batch.source_label,
            "seed_count": len(seed_routes),
            "message": batch.failure_reason,
            "summary": f"依赖在调用期间变化：{basis_error}",
        }

    rebuilt = _with_seeds(search_input, seed_routes=seed_routes, seed_sources=seed_sources)
    ga_started = time.monotonic()
    ga_result = search_services.run_measured_search(rebuilt, params, seed=seed)
    ga_ms = int((time.monotonic() - ga_started) * 1000)

    prepared_ga = {
        "trip": trip,
        "mode": mode,
        "condition": condition,
        "snapshot": prepared["snapshot"],
        "search_input": rebuilt,
        "result": ga_result,
        "trip_revision": prepared["basis"]["trip_revision"],
        "stale_reasons": [],
    }

    with transaction.atomic():
        for record in call_records:
            _record_call(batch=batch, **record)

    run_result = search_services._persist_run(
        prepared=prepared_ga, source=source, request_key=f"ai:{batch.request_key}"
    )

    with transaction.atomic():
        batch.refresh_from_db()
        if run_result.get("ok"):
            batch.search_run_id = run_result.get("run_id")
        elif run_result.get("run_id"):
            batch.failure_reason = (f"搜索提交被拒绝，运行记录 #{run_result['run_id']} 已保留原依据")[:200]
        if blockers or (degradation and run_result.get("ok")):
            # 无可用候选（或额度/配置阻断）时明确标记退化，即使纯 GA 找到了方案
            batch.status = AiBatchStatus.DEGRADED
        elif run_result.get("ok"):
            batch.status = AiBatchStatus.SUCCEEDED
        elif run_result.get("status") == "no_feasible":
            batch.status = AiBatchStatus.DEGRADED
            batch.degradation_reason = (degradation or "GA 未发现可行方案")[:200]
        else:
            batch.status = AiBatchStatus.FAILED
            batch.failure_reason = str(run_result.get("message", ""))[:200]
        batch.attempts = attempts
        batch.calculations = calculations
        batch.candidates = redact_mapping(candidates)
        batch.derived_seeds = redact_mapping(derived)
        batch.first_pass_stage = first_pass_stage
        batch.degradation_reason = (degradation or batch.degradation_reason)[:200]
        _stamp_timing(
            batch,
            {
                "model_ms": model_ms,
                "candidate_calc_ms": calc_ms,
                "ga_ms": ga_ms,
                # 端到端耗时（含模型等待与 GA），不小于其中任一阶段
                "total_ms": int((time.monotonic() - started) * 1000),
            },
        )
        batch.input_snapshot = input_to_dict(rebuilt)
        batch.snapshot_key = rebuilt.snapshot_key
        batch.budget_cents = int(
            (batch.calls.aggregate(total=models.Sum("settled_micros"))["total"] or 0) // ai_budget.MICROS_PER_CENT
        )
        batch.save(
            update_fields=[
                "search_run", "status", "failure_reason", "degradation_reason", "attempts",
                "calculations", "candidates", "derived_seeds", "first_pass_stage", "timing",
                "input_snapshot", "snapshot_key", "budget_cents", "duration_ms",
            ]
        )

    return {
        "ok": batch.status in {AiBatchStatus.SUCCEEDED, AiBatchStatus.DEGRADED},
        "batch_id": batch.pk,
        "status": batch.status,
        "run_id": run_result.get("run_id"),
        "preview_id": run_result.get("preview_id"),
        "attempts": batch.attempts,
        "calculations": batch.calculations,
        "degradation_reason": batch.degradation_reason,
        "source": batch.source_label,
        "seed_count": len(seed_routes),
        "summary": f"AI 候选 {len(seed_routes)} 条进入 GA；模型尝试 {batch.attempts} 次、候选核算 {batch.calculations} 次",
    }


def _with_seeds(search_input, *, seed_routes, seed_sources):
    return search_input.__class__(
        **{
            **{
                key: getattr(search_input, key)
                for key in (
                    "mode", "date", "origin_id", "depart_sod", "deadline_sod", "budget_cents",
                    "interest_tags", "reservation_ids", "rest_intervals", "nodes", "legs",
                    "searchable_ids", "must_visit_ids", "candidate_ids", "adapter_conflicts",
                    "node_blocks", "fixed_order", "execution", "dataset_note", "request_id",
                )
            },
            "seed_routes": tuple(seed_routes),
            "seed_sources": tuple(seed_sources),
            "snapshot_key": "",
        }
    )


def _candidate_context(search_input, *, feedback) -> str:
    """给模型的核算事实：票价、开放/游玩/休息/预约、有向路段、执行位置与已付。"""

    names = _place_names()
    nodes = {node.node_id: node for node in search_input.nodes}
    lines = ["候选景点（ID=名称 | 门票分 | 游玩秒 | 开放窗口 | 需预约 | 可休息）："]
    for code in search_input.searchable_ids:
        node = nodes.get(code)
        if node is None:
            lines.append(f"- {code}={names.get(code, code)}")
            continue
        windows = "、".join(f"{_hhmm(item.start_sod)}-{_hhmm(item.end_sod)}" for item in node.open_windows) or "未知"
        ticket = node.ticket.cents if node.ticket.cents is not None else "未知"
        duration = node.visit_duration.seconds if node.visit_duration.seconds is not None else "未知"
        lines.append(
            f"- {code}={names.get(code, code)} | 门票 {ticket} | 游玩 {duration} | 开放 {windows}"
            f" | 需预约 {'是' if node.requires_reservation else '否'}"
            f" | 可休息 {'是' if node.rest_allowed else '否'}"
        )
    lines.append("必去景点：" + ("、".join(search_input.must_visit_ids) or "无"))
    lines.append(f"出发秒：{search_input.depart_sod}；返程截止秒：{search_input.deadline_sod}")
    lines.append(f"单人门票预算（分）：{search_input.budget_cents}")
    lines.append(f"兴趣标签：{'、'.join(search_input.interest_tags) or '无'}")
    if search_input.rest_intervals:
        lines.append(
            "固定休息：" + "、".join(f"{_hhmm(i.start_sod)}-{_hhmm(i.end_sod)}" for i in search_input.rest_intervals)
        )
    if search_input.reservation_ids:
        lines.append("已确认预约：" + "、".join(search_input.reservation_ids))
    leg_rows = [f"{item.from_node_id}->{item.to_node_id} {item.seconds}秒" for item in search_input.legs]
    lines.append("有向路段（部分）：" + "；".join(leg_rows[:40]))
    execution = search_input.execution
    if execution is not None:
        lines.append(f"当前时刻秒：{execution.current_sod}；当前位置：{execution.current_location_id}")
        if execution.current_activity is not None:
            lines.append(
                f"当前活动：{execution.current_activity.node_id}"
                f"（预计离开 {_hhmm(execution.current_activity.estimated_leave_sod)}）"
            )
        else:
            lines.append("当前没有进行中的游览活动")
        paid = [f"{item.node_id}={item.amount.cents}" for item in execution.payments]
        lines.append("已确认支付：" + ("、".join(paid) or "无"))
        lines.append(f"已完成景点：{'、'.join(item.node_id for item in execution.visits) or '无'}")
    if feedback:
        lines.append("上一次的反馈（具体约束与偏差）：" + "；".join(feedback))
    return "\n".join(lines)


def _verify_candidate(order, *, search_input) -> dict:
    """候选统一核算：复用 T3 的评价器与排序键，不另写规则。"""

    from routesearch import RouteEvaluator

    evaluator = RouteEvaluator(search_input)
    evaluation = evaluator.evaluate(tuple(order))
    result = evaluation.result
    return {
        "formally_passed": bool(evaluation.formally_passed),
        "fully_calculable": bool(evaluation.fully_calculable),
        "interest_score": evaluation.interest_score,
        "planned_count": evaluation.planned_count,
        "drive_seconds": evaluation.drive_seconds,
        "conflict_codes": [item.code for item in (result.conflicts if result is not None else ())],
        "conflict_messages": [item.message for item in (result.conflicts if result is not None else ())],
        "adapter_conflicts": [item.get("code") for item in evaluation.adapter_conflicts],
    }


def _derive_candidate(error: AiSchemaError, raw_json, *, search_input, attempt: int, is_mock: bool) -> dict:
    """非法/重复/缺必去的候选：保留原失败，必要时另存派生个体（不改写原结果）。"""

    entry = {
        "attempt": attempt,
        "status": "rejected",
        "error_code": error.code,
        "message": redact(error.message, limit=200),
        "order": list(raw_json.get("order", [])) if isinstance(raw_json, dict) else [],
        "source": "mock" if is_mock else "live",
    }
    derived = None
    if error.code == "MUST_VISIT_MISSING" and isinstance(raw_json, dict):
        raw_order = [code for code in raw_json.get("order", []) if code in set(search_input.searchable_ids)]
        if raw_order and len(set(raw_order)) == len(raw_order):
            individual, added = derive_from_seed_route(
                tuple(raw_order), search_input.searchable_ids, search_input.searchable_must_visit_ids
            )
            derived = {
                "attempt": attempt,
                "order": list(individual.route),
                "added_must_visit": sorted(added),
                "note": "补必去后的派生个体；原候选失败结论保留不改写",
            }
            entry["derived_order"] = list(individual.route)
    return {"candidate": entry, "derived": derived}


# --------------------------------------------------------------------------- #
# 独立建议
# --------------------------------------------------------------------------- #


def run_standalone_suggestion(
    *, user, trip: Trip, expected_revision: int, user_text: str, request_key: str, transport=None
) -> tuple[dict, bool]:
    """独立入口：最多 1 次模型调用、至多 3 条候选核算，**不启动 GA**。"""

    text = str(user_text or "")
    return _ai_request(
        owner=user,
        trip=trip,
        kind=AiBatchKind.SUGGESTION,
        request_key=request_key,
        intent={"action": "ai-suggest", "text": text},
        prepare=lambda: _prepare_suggestion(trip=trip, expected_revision=expected_revision, user_text=text),
        run=lambda batch, prepared: _run_suggestion(batch=batch, prepared=prepared),
    )


def _prepare_suggestion(*, trip: Trip, expected_revision: int, user_text: str) -> dict:
    trip.refresh_from_db()
    if trip.status == TripStatus.FINISHED:
        raise StateNotAllowed("已结束行程不能生成新建议。")
    if expected_revision != trip.revision:
        raise StaleRevision("页面已过期，请刷新后重新提交。")
    condition = trip.current_condition
    if condition is None:
        raise InvalidInput("请先确认条件。")
    mode = search_services.mode_for(trip)
    catalog_before = int(CatalogState.current())
    search_input, snapshot = search_services.compile_search_input(trip=trip, condition=condition, mode=mode)
    if catalog_before != int(CatalogState.current()):
        raise StaleRevision("读取资料期间公共资料发生变化，请重试。")
    blocker = preflight_blocker(search_input)
    if blocker:
        raise StateNotAllowed(blocker)
    return {
        "trip": trip,
        "condition": condition,
        "search_input": search_input,
        "snapshot": snapshot,
        "user_text": str(user_text),
        "basis": _basis(trip=trip, condition=condition),
    }


def _run_suggestion(*, batch: AiBatch, prepared: dict) -> dict:
    trip = prepared["trip"]
    condition = prepared["condition"]
    search_input = prepared["search_input"]
    client = build_client()
    config = client.config
    is_mock = client.transport.name == SOURCE_MOCK
    started = time.monotonic()
    model_ms = 0
    calc_ms = 0

    allowed = set(search_input.searchable_ids)
    reservation, blockers = _reserve_for_call(config=config, is_mock=is_mock, stage="suggestion")
    if blockers:
        from aiadapter import ClientResult

        result = ClientResult(
            chat=None,
            error_code="AI_NO_KEY" if not config.has_key else "AI_BUDGET_EXHAUSTED",
            error_message="；".join(blockers),
            detail={"blockers": blockers},
        )
    else:
        model_started = time.monotonic()
        result = client.chat(
            stage="suggestion",
            user_text=prepared["user_text"] or "请给出至多三条候选顺序。",
            context=_candidate_context(search_input, feedback=[]),
        )
        model_ms = int((time.monotonic() - model_started) * 1000)

    items: list[dict] = []
    error_code = result.error_code
    error_message = result.error_message
    truncated = False
    dropped = 0
    suggestion_reply = ""
    if result.ok:
        raw_json, parse_error = parse_content_json(result.chat.content)
        if parse_error is not None:
            error_code, error_message = parse_error.code, parse_error.message
        else:
            try:
                suggestion = parse_suggestion(raw_json, allowed_ids=allowed)
                truncated, dropped = suggestion.truncated, suggestion.dropped
                suggestion_reply = redact(suggestion.reply, limit=400)
                calc_started = time.monotonic()
                for index, item in enumerate(suggestion.items, start=1):
                    verdict = _verify_candidate(item.order, search_input=search_input)
                    items.append(
                        {
                            "index": index,
                            "order": list(item.order),
                            "reason": redact(item.reason, limit=200),
                            "verdict": verdict,
                            "source": "mock" if is_mock else "live",
                        }
                    )
                calc_ms = int((time.monotonic() - calc_started) * 1000)
            except AiSchemaError as exc:
                error_code, error_message = exc.code, exc.message

    attempts = 0 if blockers else 1
    with transaction.atomic():
        if not blockers:
            _record_call(
                batch=batch,
                stage="suggestion",
                attempt_no=1,
                result=result,
                reservation=reservation,
                duration_ms=model_ms,
            )
        basis_error = _basis_changed(trip=trip, condition=condition, basis=prepared["basis"])
        if basis_error:
            batch.status = AiBatchStatus.REJECTED
            batch.failure_reason = f"调用期间{basis_error}，该建议已过期。"[:200]
        elif items:
            batch.status = AiBatchStatus.SUCCEEDED
        else:
            batch.status = AiBatchStatus.FAILED
            batch.failure_reason = (error_message or "没有可用建议")[:200]
        batch.attempts = attempts
        batch.calculations = len(items)
        batch.candidates = redact_mapping(items)
        _stamp_timing(
            batch,
            {
                "model_ms": model_ms,
                "candidate_calc_ms": calc_ms,
                "total_ms": int((time.monotonic() - started) * 1000),
            },
        )
        batch.input_snapshot = input_to_dict(search_input)
        batch.snapshot_key = search_input.snapshot_key
        batch.save(
            update_fields=[
                "status", "failure_reason", "attempts", "calculations", "candidates",
                "timing", "duration_ms", "input_snapshot", "snapshot_key",
            ]
        )

    return {
        "ok": bool(items) and batch.status == AiBatchStatus.SUCCEEDED,
        "batch_id": batch.pk,
        "status": batch.status,
        "items": items,
        "reply": suggestion_reply,
        "truncated": truncated,
        "dropped": dropped,
        "error_code": error_code,
        "message": error_message,
        "source": batch.source_label,
        "summary": f"独立建议 {len(items)} 条（未启动 GA）",
    }


# --------------------------------------------------------------------------- #
# 解释（基于核算结构，不新增事实）
# --------------------------------------------------------------------------- #


def explain_result(result_payload: dict, *, names: dict | None = None) -> dict:
    """把核算结构翻译成说明；无法确定的内容明确写未知。"""

    names = names or {}
    lines: list[str] = []
    for item in result_payload.get("conflicts") or []:
        node = item.get("node_id")
        where = f"（{names.get(node, node)}）" if node else ""
        lines.append(f"冲突 {item.get('code')}{where}：{item.get('message')}")
    for item in result_payload.get("deviations") or []:
        lines.append(f"偏差 {item.get('code')}：{item.get('message')}")
    verdicts = {
        "fully_calculable": result_payload.get("fully_calculable"),
        "timeline_feasible": result_payload.get("timeline_feasible"),
        "budget_passed": result_payload.get("budget_passed"),
        "formally_passed": result_payload.get("formally_passed"),
    }
    unknown = [key for key, value in verdicts.items() if value is None]
    summary = "；".join(
        f"{label}={'通过' if verdicts[key] else '未通过'}"
        for key, label in (
            ("fully_calculable", "可完整核算"),
            ("timeline_feasible", "时间轴可行"),
            ("budget_passed", "预算通过"),
            ("formally_passed", "正式通过"),
        )
        if verdicts[key] is not None
    )
    return {
        "summary": summary or "未知",
        "lines": lines,
        "unknown": unknown,
        "note": "说明只依据核算结构；模型措辞不作为已核实事实，未列出的一律视为未知。",
    }


# --------------------------------------------------------------------------- #
# 查询
# --------------------------------------------------------------------------- #


def own_batch(user, trip: Trip, batch_id) -> AiBatch:
    batch = trip.ai_batches.filter(pk=batch_id, owner=user).first()
    if batch is None:
        raise NotFoundOrForbidden("AI 批次不存在或不属于当前用户。")
    return batch


def own_patch(user, trip: Trip, patch_id) -> ConditionPatch:
    patch = trip.condition_patches.filter(pk=patch_id, owner=user).first()
    if patch is None:
        raise NotFoundOrForbidden("条件变更建议不存在或不属于当前用户。")
    return patch


__all__ = [
    "MAX_CANDIDATE_CALCULATIONS",
    "PREFLIGHT_BLOCKING_CODES",
    "preflight_blocker",
    "MAX_MODEL_ATTEMPTS",
    "ai_config",
    "ai_status",
    "apply_condition_patch",
    "build_client",
    "explain_result",
    "intent_digest",
    "own_batch",
    "own_patch",
    "propose_condition_patch",
    "run_ai_assisted_search",
    "run_standalone_suggestion",
]
