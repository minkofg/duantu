"""请求级生成记录：在**参数/版本预检阶段**先留请求结果，不依赖 SearchRun/AiBatch。

`SearchRun` / `AiBatch` 是预检通过之后才建的，只聚合它们会漏掉输入错误、系统异常等请求，
因此生成入口在预检前先写一条 `GenerationRequest`，并保留终态。

归并协议（D11）：
- 纯 GA 一次请求一条；
- AI＋GA 的 `AiBatch` + `SearchRun` 记为**同一条**（同一条记录上挂两个外键）；
- 修正、候选核算、代际、最终复核、同 key 同意图重放**不重复计量**；
- 人工核算、需求澄清、独立建议**不计生成量**（模型调用与费用另计实际 `AiCall`）。

留痕时机与归属：
- **HTTP 入口**（`planning/views.py`）在归属校验通过之后、参数解析之前调用 `start()`，
  用 `form_intent()` 从原始表单取意图，因此 `population=abc`、非法 `expected_revision`
  这类参数预检失败也留终态；越权/未登录在归属校验就退出，不会记到他人名下；
- 服务层（`search_services` / `ai_services`）接受调用方传入的 `record`，不重复建记录；
  非 HTTP 调用方（管理命令、测试、受控实验入口）不传 `record` 时由服务层自己建。
"""

from __future__ import annotations

import hashlib
import json

from django.db import transaction

from .errors import DomainError, IdempotencyConflict, InvalidInput, NotFoundOrForbidden, StaleRevision, StateNotAllowed

#: 结果分类
OUTCOME_PROCESSING = "processing"
OUTCOME_INPUT_ERROR = "input_error"
OUTCOME_SYSTEM_ERROR = "system_error"
OUTCOME_GENERATION_FAILED = "generation_failed"
OUTCOME_NO_FEASIBLE = "no_feasible"
OUTCOME_CONSTRAINT_FAILED = "constraint_failed"
OUTCOME_PASSED = "passed"

TERMINAL_OUTCOMES = (
    OUTCOME_INPUT_ERROR,
    OUTCOME_SYSTEM_ERROR,
    OUTCOME_GENERATION_FAILED,
    OUTCOME_NO_FEASIBLE,
    OUTCOME_CONSTRAINT_FAILED,
    OUTCOME_PASSED,
)

#: 来源只能由可信入口/管理员工具给出；普通 POST 不能伪造
SOURCE_MANUAL = "manual"
SOURCE_DEVELOPMENT = "development"
SOURCE_EXPERIMENT = "experiment"
SOURCE_LEGACY = "legacy"
TRUSTED_SOURCES = (SOURCE_MANUAL, SOURCE_DEVELOPMENT, SOURCE_EXPERIMENT, SOURCE_LEGACY)

#: 预检阶段可判定的拒绝：都算输入错误（请求已被拒绝，不进入生成）
PREFLIGHT_REJECTIONS = (InvalidInput, StateNotAllowed, StaleRevision, IdempotencyConflict, NotFoundOrForbidden)


#: HTTP 入口参与「请求意图」判定的表单字段；顺序固定，便于稳定哈希。
#: 只放**请求内容**（算法参数与种子）。并发令牌（expected_revision）与页面选择（plan_id）
#: 不属于请求意图：把它们算进来会让「同一次请求重投」被误判成换了内容。
INTENT_FIELDS = (
    "seed",
    "population",
    "elites",
    "tournament_size",
    "crossover_rate",
    "mutation_rate",
    "max_generations",
    "max_submissions",
    "wall_clock_limit_seconds",
)


def intent_digest(payload: dict) -> str:
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def normalise_source(value) -> str:
    """把来源收敛到受控取值；不认识的一律按日常使用，绝不照抄调用方字符串。"""

    text = str(value or "").strip().lower()
    return text if text in TRUSTED_SOURCES else SOURCE_MANUAL


def form_intent(action: str, data, *, source: str = SOURCE_MANUAL) -> dict:
    """从**原始表单**构造请求意图（不依赖参数解析是否成功）。

    存在的理由：参数预检失败（例如 `population=abc`）也要在预检前留下请求痕迹，
    此时拿不到解析后的参数对象，只能用原始字段。因此：

    - 同一请求标识重投同一份表单 → 意图摘要相同，只算原请求；
    - 同一请求标识换了表单内容 → 摘要不同，明确拒绝并审计，不覆盖原结果；
    - 来源由入口固定传入，**不读表单里的 `source`**，普通 POST 无法伪造实验来源。
    """

    payload = {"action": str(action), "source": normalise_source(source)}
    getter = getattr(data, "get", None)
    for field in INTENT_FIELDS:
        value = getter(field) if callable(getter) else None
        payload[field] = "" if value in (None, "") else str(value).strip()
    return payload


#: 审计列表最多保留的条数
AUDIT_LIMIT = 10
#: detail 读改写（CAS）的重试次数；竞争窗口极短，重试足够
DETAIL_CAS_ATTEMPTS = 8


def _append_audit(record, *, key: str, entry: dict) -> bool:
    """在记录的 detail 上**原子地追加**一条审计——审计写入的单一入口。

    契约：只追加目标审计字段；**绝不覆盖** status / error_code / response / 退化标记等原结果。

    做法：把「刚读到的整份 detail」当作 CAS 期望值，
    `filter(pk, detail=<读到的值>).update(detail=<合并后的值>)`。
    并发修改（例如归属者刚写入原响应）会让 UPDATE 命中 0 行，此时**重读最新 detail 再合并重试**，
    因此不会用旧整份 JSON 覆盖别人刚写进去的新响应。
    重试用尽时用**单条 SQL 原子追加**兜底；再失败就返回 False（宁可不写，也不覆盖原结果）。
    """

    from .models import GenerationRequest

    for _attempt in range(DETAIL_CAS_ATTEMPTS):
        fresh = GenerationRequest.objects.filter(pk=record.pk).first()
        if fresh is None:
            return False
        old = dict(fresh.detail or {})
        merged = dict(old)
        merged[key] = (list(old.get(key) or []) + [entry])[-AUDIT_LIMIT:]
        if GenerationRequest.objects.filter(pk=record.pk, detail=old).update(detail=merged):
            return True
    return _append_audit_sql(record, key=key, entry=entry)


def _append_audit_sql(record, *, key: str, entry: dict) -> bool:
    """兜底：单条 SQL 原子追加到数组末尾（只改这一个字段）。"""

    from django.db import connection

    from .models import GenerationRequest

    payload = json.dumps(entry, ensure_ascii=False, default=str)
    table = GenerationRequest._meta.db_table
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE {table} SET detail = json_insert(COALESCE(detail, '{{}}'), %s, json(%s)) "
                "WHERE id = %s",
                [f"$.{key}[#]", payload, record.pk],
            )
            return cursor.rowcount > 0
    except Exception:  # noqa: BLE001 - 审计写入失败不影响主流程，也不覆盖任何字段
        return False


def _merge_detail(record, updates: dict) -> bool:
    """把若干顶层键合并进 detail，同样是**读改写 CAS + 重试**。

    用于归属者落终态时写 message/response/http_status：与审计追加走同一套 CAS，
    因此两个方向都不会互相覆盖（既不会用旧 JSON 覆盖新响应，也不会把并发审计抹掉）。
    """

    from .models import GenerationRequest

    if not updates:
        return True
    for _attempt in range(DETAIL_CAS_ATTEMPTS):
        fresh = GenerationRequest.objects.filter(pk=record.pk).first()
        if fresh is None:
            return False
        old = dict(fresh.detail or {})
        merged = dict(old)
        merged.update(updates)
        if GenerationRequest.objects.filter(pk=record.pk, detail=old).update(detail=merged):
            return True
    return False


def _audit_rejection(existing, digest: str, *, code: str, reason: str) -> None:
    """在原记录上追加一次拒绝审计；**不改原结果、不改原状态**。"""

    _append_audit(
        existing,
        key="rejected_replays",
        entry={"digest": digest, "code": code, "reason": reason},
    )


def outcome_for_exception(exc: Exception) -> str:
    if isinstance(exc, PREFLIGHT_REJECTIONS):
        return OUTCOME_INPUT_ERROR
    if isinstance(exc, DomainError):
        return OUTCOME_INPUT_ERROR
    return OUTCOME_SYSTEM_ERROR


def start(*, owner, trip, mode: str, source: str, request_key: str, intent: dict):
    """预检前写入请求记录；返回 (记录, 是否新建)。

    同 key 同意图重投复用原记录（不重复计量）；同 key 不同载荷**拒绝且不覆盖原记录**，
    只在原记录上追加拒绝审计。

    没有可证明意图摘要的历史记录（`intent_digest` 为空）**不能**静默接纳任何新载荷：
    此时无法证明是同一次请求，因此拒绝重放并留审计。要迁移这类记录，必须走
    「补齐可验证摘要」的显式迁移（比对原请求的可核查字段），而不是回填一个假哈希。
    """

    from .models import GenerationRequest

    digest = intent_digest(intent)
    source = normalise_source(source)
    existing = GenerationRequest.objects.filter(owner=owner, trip=trip, request_key=request_key).first()
    if existing is not None:
        if not existing.intent_digest:
            _audit_rejection(
                existing,
                digest,
                code="UNVERIFIABLE_INTENT",
                reason="原记录没有可验证的意图摘要，无法证明是同一请求",
            )
            raise IdempotencyConflict(
                "该请求标识的原记录缺少可验证的意图摘要，无法证明是同一请求，已拒绝；原结果保持不变。"
            )
        if existing.intent_digest != digest:
            _audit_rejection(existing, digest, code=IdempotencyConflict.code, reason="同键换了请求内容")
            raise IdempotencyConflict("同一请求标识被用于不同内容，已拒绝。")
        return existing, False

    with transaction.atomic():
        record = GenerationRequest.objects.create(
            owner=owner,
            trip=trip,
            mode=mode,
            source=source,
            status=OUTCOME_PROCESSING,
            request_key=request_key,
            intent_digest=digest,
            detail={"strategy": {"ai-search": "ai_ga", "ga-search": "ga"}.get(intent.get("action"), "unknown")},
            trip_revision=trip.revision if trip is not None else 0,
            catalog_revision=_catalog_revision(),
        )
    return record, True


def finish(
    record,
    *,
    outcome: str,
    error_code: str = "",
    message: str = "",
    detail: dict | None = None,
    response: dict | None = None,
    http_status: int | None = None,
    owned: bool = True,
):
    """写入终态：**带 processing 条件的原子提交**。

    协议：
    - 先读一次当前行（并发探针的观察点，也用于终态判断）；
    - 已结束 → 只追加 `ignored_finishes` 审计，**不覆盖**原状态/错误码/结果；
    - 未结束 → `filter(pk, status=processing).update(status, error_code)` 做**单条原子 CAS**：
      两个连接都读到 processing 时，只有一个能写入终态，后写者命中 0 行，
      于是走「重读真实终态 + 只追加审计」的失败分支，**不会覆盖先写者**；
    - 终态落定后，detail 的键用 `_merge_detail`（同样是读改写 CAS + 重试）合并，
      因此并发审计追加不会被旧整份 JSON 抹掉，也不会反过来覆盖刚写的响应；
    - `owned=False`（本请求只是同一标识的**并发重复尝试**，不是它的归属者）时，
      只追加 `concurrent_attempts` 审计并返回，**绝不落任何终态**——
      实际生成完成后由归属者落自己的终态，重复请求的异常/处理中响应不得把原生成提前定性。
    """

    from .models import GenerationRequest

    if record is None:
        return None
    fresh = GenerationRequest.objects.filter(pk=record.pk).first()
    if fresh is None:
        return None

    if fresh.is_terminal:
        if outcome != fresh.status or str(error_code or "") != (fresh.error_code or ""):
            _append_audit(
                fresh,
                key="ignored_finishes",
                entry={
                    "outcome": str(outcome),
                    "error_code": str(error_code or "")[:32],
                    "kept": fresh.status,
                },
            )
        record.refresh_from_db()
        return record

    if not owned:
        _append_audit(
            fresh,
            key="concurrent_attempts",
            entry={
                "outcome": str(outcome),
                "error_code": str(error_code or "")[:32],
                "kept": fresh.status,
            },
        )
        record.refresh_from_db()
        return record

    updates: dict = {}
    if detail:
        updates.update(detail)
    if message:
        updates["message"] = str(message)[:300]
    if response is not None:
        updates["response"] = _bounded_response(response)
    if http_status is not None:
        updates["http_status"] = int(http_status)

    updated = GenerationRequest.objects.filter(pk=fresh.pk, status=OUTCOME_PROCESSING).update(
        status=outcome, error_code=str(error_code or "")[:32]
    )
    if updated == 0:
        # 竞争失败：别人已经落了终态。重读真实终态，只追加审计，不覆盖原结果。
        current = GenerationRequest.objects.filter(pk=fresh.pk).first()
        if current is not None and (
            outcome != current.status or str(error_code or "") != (current.error_code or "")
        ):
            _append_audit(
                current,
                key="ignored_finishes",
                entry={
                    "outcome": str(outcome),
                    "error_code": str(error_code or "")[:32],
                    "kept": current.status,
                    "reason": "CAS_MISSED_PROCESSING",
                },
            )
        record.refresh_from_db()
        return record

    # 抢到终态的那一方才写 detail；用 CAS 合并，不会覆盖并发追加的审计
    _merge_detail(fresh, updates)
    record.refresh_from_db()
    return record


#: 重放响应里保留的键：足以复现原结果的页面跳转与提示，不塞进整份快照
REPLAY_RESPONSE_KEYS = (
    "ok",
    "status",
    "run_id",
    "batch_id",
    "preview_id",
    "stop_reason",
    "trip_revision",
    "counts",
    "best_order",
    "attempts",
    "calculations",
    "degradation_reason",
    "source",
    "message",
    "stale_reasons",
)


def _bounded_response(response: dict) -> dict:
    """只保留复现原结果需要的字段，避免把大对象写进记录。"""

    if not isinstance(response, dict):
        return {}
    return {key: response[key] for key in REPLAY_RESPONSE_KEYS if key in response}


def _linked_ids(record) -> tuple[int | None, int | None]:
    """找出这条请求对应的运行/批次。

    正常情况下外键已经挂好；异常终止（例如落库被打断）时外键可能还是空的，
    此时按「同一行程 + 同一请求标识」回查，仍然**只重现原结果**，不重新生成。
    """

    from .models import AiBatch, SearchRun

    run_id = record.search_run_id
    batch_id = record.ai_batch_id
    if record.trip_id:
        if run_id is None:
            run_id = (
                SearchRun.objects.filter(trip_id=record.trip_id, request_key=record.request_key)
                .values_list("pk", flat=True)
                .first()
            )
        if batch_id is None:
            batch_id = (
                AiBatch.objects.filter(trip_id=record.trip_id, request_key=record.request_key)
                .values_list("pk", flat=True)
                .first()
            )
    return run_id, batch_id


def terminal_replay(record) -> dict | None:
    """已结束请求的重投结果；未结束返回 None。

    返回的是**原结论**：原请求当初是输入错误就还是输入错误（含原状态码与原原因），
    原请求成功就还是那次成功的运行/批次。调用方据此重现，不得重新生成、额外调用，
    也不得把原失败变通过。
    """

    if record is None or not record.is_terminal:
        return None
    detail = dict(record.detail or {})
    stored = detail.get("response")
    payload = dict(stored) if isinstance(stored, dict) else {}
    run_id, batch_id = _linked_ids(record)
    status = str(payload.get("status") or record.status)
    return {
        "ok": record.status == OUTCOME_PASSED,
        "status": status,
        "request_status": record.status,
        "error_code": record.error_code or str(payload.get("error_code") or ""),
        "message": str(detail.get("message") or payload.get("message") or ""),
        "http_status": int(detail.get("http_status") or 400),
        "run_id": payload.get("run_id") or run_id,
        "batch_id": payload.get("batch_id") or batch_id,
        "preview_id": payload.get("preview_id"),
        "stop_reason": payload.get("stop_reason", ""),
        "counts": payload.get("counts") or {},
        "attempts": payload.get("attempts", 0),
        "calculations": payload.get("calculations", 0),
        "degradation_reason": payload.get("degradation_reason", ""),
        "source": payload.get("source", ""),
        "replayed": True,
        "terminal_replay": True,
    }


def outcome_from_generation(response: dict) -> str:
    """按**实际运行/最终核算结论**分类，不看「请求有没有正常结束」。

    `response["ok"]` 只表示本次请求被正常处理并落库（例如预算内未发现可行解也是
    `ok=True`），**不等于**路线满足约束；因此：

    - `no_feasible` → 预算内未发现可行解；
    - `failed` → 生成失败；
    - `succeeded` / `degraded` → 只有真正产出可采用结果（`preview_id` 存在，
      即最终复核正式通过）才算通过，否则算约束未通过；
    - 其它情况一律按未通过处理，不以「调用没抛异常」当通过。
    """

    status = str(response.get("status") or "")
    produced = response.get("preview_id") is not None
    if status == "no_feasible":
        return OUTCOME_NO_FEASIBLE
    if status == "failed":
        return OUTCOME_GENERATION_FAILED
    if status in {"succeeded", "degraded"}:
        return OUTCOME_PASSED if produced else OUTCOME_CONSTRAINT_FAILED
    return OUTCOME_PASSED if (response.get("ok") and produced) else OUTCOME_CONSTRAINT_FAILED


def link(record, *, ai_batch_id=None, search_run_id=None):
    from .models import GenerationRequest

    if record is None:
        return None
    fields = {}
    if ai_batch_id:
        fields["ai_batch_id"] = ai_batch_id
    if search_run_id:
        fields["search_run_id"] = search_run_id
    if fields:
        GenerationRequest.objects.filter(pk=record.pk).update(**fields)
        record.refresh_from_db()
    return record


def outcome_from_generation(response: dict) -> str:
    """按**实际运行/最终核算结论**分类，不看「请求有没有正常结束」。

    `response["ok"]` 只表示本次请求被正常处理并落库（例如预算内未发现可行解也是
    `ok=True`），**不等于**路线满足约束；因此：

    - `no_feasible` → 预算内未发现可行解；
    - `failed` → 生成失败；
    - `succeeded` / `degraded` → 只有真正产出可采用结果（`preview_id` 存在，
      即最终复核正式通过）才算通过，否则算约束未通过；
    - 其它情况一律按未通过处理，不以「调用没抛异常」当通过。
    """

    status = str(response.get("status") or "")
    produced = response.get("preview_id") is not None
    if status == "no_feasible":
        return OUTCOME_NO_FEASIBLE
    if status == "failed":
        return OUTCOME_GENERATION_FAILED
    if status in {"succeeded", "degraded"}:
        return OUTCOME_PASSED if produced else OUTCOME_CONSTRAINT_FAILED
    return OUTCOME_PASSED if (response.get("ok") and produced) else OUTCOME_CONSTRAINT_FAILED


def _catalog_revision() -> int:
    from catalog.models import CatalogState

    try:
        return int(CatalogState.current())
    except Exception:  # noqa: BLE001 - 记录用途，不因读状态失败而影响主流程
        return 0


__all__ = [
    "INTENT_FIELDS",
    "OUTCOME_CONSTRAINT_FAILED",
    "OUTCOME_GENERATION_FAILED",
    "OUTCOME_INPUT_ERROR",
    "OUTCOME_NO_FEASIBLE",
    "OUTCOME_PASSED",
    "OUTCOME_PROCESSING",
    "OUTCOME_SYSTEM_ERROR",
    "REPLAY_RESPONSE_KEYS",
    "SOURCE_DEVELOPMENT",
    "SOURCE_EXPERIMENT",
    "SOURCE_LEGACY",
    "SOURCE_MANUAL",
    "TERMINAL_OUTCOMES",
    "TRUSTED_SOURCES",
    "finish",
    "form_intent",
    "intent_digest",
    "link",
    "normalise_source",
    "outcome_for_exception",
    "outcome_from_generation",
    "start",
    "terminal_replay",
]
