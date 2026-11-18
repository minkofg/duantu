"""/manage/stats/ 合并运行统计总览与详情折叠服务。

口径与隐私约束：
- 整合单日（`GenerationRequest`）、跨日（`multiday-metrics`）与 AI 助手（`assistant-deepseek`）三类运行记录；
- 单日正式通过率分母排除 `source='legacy'` 历史记录；零分母返回「不适用」；
- 下方列表支持类型、时间范围与成功/失败筛选，结果筛选不改变顶部指标分母；
- 热门景点 & 兴趣标签 Top 5 仅聚合计数非合成真实景点与条件标签，不暴露任何私人行程、对话或执行记录；
- 微元明细、采样参数、快照指纹、GA 代数等统一收纳在单条详情的「展开技术详情」折叠区。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode

from django.core.paginator import Paginator
from django.utils import timezone

from catalog.models import Place, PlaceKind, Tag
from planning import management_metrics, stats_services as planning_stats
from planning.models import (
    AiBudget,
    AiLedger,
    AiLedgerStatus,
    ConditionVersion,
    GenerationOutcome,
    GenerationRequest,
    GenerationSource,
    IdempotencyRecord,
    MultiDayPlan,
    PlanVersion,
)

from .services import format_yuan_from_micros

STREAM_ALL = "all"
STREAM_SINGLE = "single"
STREAM_MULTIDAY = "multiday"
STREAM_ASSISTANT = "assistant"

STREAM_OPTIONS: tuple[tuple[str, str], ...] = (
    (STREAM_ALL, "全部"),
    (STREAM_SINGLE, "单日"),
    (STREAM_MULTIDAY, "跨日"),
    (STREAM_ASSISTANT, "AI 助手"),
)
VALID_STREAMS = {key for key, _label in STREAM_OPTIONS}

OUTCOME_OPTIONS: tuple[tuple[str, str], ...] = (
    ("all", "全部结果"),
    ("passed", "仅看成功"),
    ("failed", "仅看失败"),
)
VALID_OUTCOMES = {key for key, _label in OUTCOME_OPTIONS}

DEFAULT_STATS_PAGE_SIZE = 20


@dataclass(frozen=True)
class DetailField:
    label: str
    value: str
    mono: bool = False


@dataclass(frozen=True)
class StatsRow:
    """运行统计精简列表行（主表仅展示 5 列，摘要与技术详情归属抽屉与折叠区）。"""

    uid: str
    stream: str
    type_label: str
    created_at: datetime
    created_at_display: str
    outcome_bucket: str
    status_label: str
    duration_ms: int | float | None
    duration_display: str
    summary_fields: tuple[DetailField, ...]
    tech_fields: tuple[DetailField, ...]
    call_rows: tuple[dict, ...]


def format_duration_ms(value: int | float | None) -> str:
    if value is None or isinstance(value, bool):
        return "—"
    numeric = float(value)
    if numeric < 0:
        return "—"
    if numeric < 1000:
        return f"{round(numeric)} 毫秒"
    return f"{numeric / 1000:.2f} 秒"


def normalize_stats_filters(
    *,
    stream: str = STREAM_ALL,
    date_from: str = "",
    date_to: str = "",
    outcome: str = "all",
) -> tuple[str, str, str, str]:
    clean_stream = (stream or STREAM_ALL).strip().lower()
    if clean_stream not in VALID_STREAMS:
        clean_stream = STREAM_ALL

    clean_from = (date_from or "").strip()
    if planning_stats.shanghai_day_range(clean_from)[0] is None:
        clean_from = ""

    clean_to = (date_to or "").strip()
    if planning_stats.shanghai_day_range(clean_to)[1] is None:
        clean_to = ""

    clean_outcome = (outcome or "all").strip().lower()
    if clean_outcome not in VALID_OUTCOMES:
        clean_outcome = "all"

    return clean_stream, clean_from, clean_to, clean_outcome


def build_stats_query_string(
    *,
    stream: str = STREAM_ALL,
    date_from: str = "",
    date_to: str = "",
    outcome: str = "all",
    page: int | str | None = None,
) -> str:
    clean_stream, clean_from, clean_to, clean_outcome = normalize_stats_filters(
        stream=stream,
        date_from=date_from,
        date_to=date_to,
        outcome=outcome,
    )
    params: list[tuple[str, str]] = []
    if clean_stream != STREAM_ALL:
        params.append(("type", clean_stream))
    if clean_from:
        params.append(("date_from", clean_from))
    if clean_to:
        params.append(("date_to", clean_to))
    if clean_outcome != "all":
        params.append(("outcome", clean_outcome))
    if page is not None:
        try:
            page_num = int(page)
        except (TypeError, ValueError):
            page_num = 1
        if page_num > 1:
            params.append(("page", str(page_num)))
    return urlencode(params)


def _apply_date_range(qs, field_name: str, start: datetime | None, end: datetime | None):
    if start is not None:
        qs = qs.filter(**{f"{field_name}__gte": start})
    if end is not None:
        qs = qs.filter(**{f"{field_name}__lt": end})
    return qs


def _is_num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _single_duration_ms(row: GenerationRequest) -> int | float | None:
    batch = row.ai_batch
    run = row.search_run
    if batch is not None:
        timing = batch.timing or {}
        if _is_num(timing.get("total_ms")):
            return timing["total_ms"]
    if run is not None and _is_num(run.duration_ms):
        return run.duration_ms
    if batch is not None and _is_num(batch.duration_ms) and batch.duration_ms > 0:
        return batch.duration_ms
    return None


def _collect_single_rows(start: datetime | None, end: datetime | None) -> tuple[list[StatsRow], dict]:
    qs = (
        GenerationRequest.objects.select_related("search_run", "ai_batch")
        .prefetch_related("ai_batch__calls")
        .order_by("-created_at", "-id")
    )
    qs = _apply_date_range(qs, "created_at", start, end)

    rows: list[StatsRow] = []
    formal_terminal = 0
    formal_passed = 0
    durations: list[float] = []

    for req in qs:
        if req.status == GenerationOutcome.PASSED:
            bucket = "passed"
            status_label = "成功"
        elif req.status == GenerationOutcome.PROCESSING:
            bucket = "processing"
            status_label = "处理中"
        else:
            bucket = "failed"
            status_label = req.get_status_display()

        duration_ms = _single_duration_ms(req)
        if req.source != GenerationSource.LEGACY and req.status != GenerationOutcome.PROCESSING:
            formal_terminal += 1
            if req.status == GenerationOutcome.PASSED:
                formal_passed += 1
        if duration_ms is not None:
            durations.append(float(duration_ms))

        run = req.search_run
        batch = req.ai_batch
        detail = dict(req.detail or {})
        calls = list(batch.calls.all()) if batch is not None else []
        known_micros = sum(
            int(c.settled_micros) for c in calls if c.settled_micros is not None and c.cost_basis == "estimate"
        )

        summary_fields: list[DetailField] = [
            DetailField("记录类型", "单日规划"),
            DetailField("规划模式", req.get_mode_display()),
            DetailField("触发来源", req.get_source_display()),
            DetailField("处理结果", status_label),
            DetailField("生成耗时", format_duration_ms(duration_ms)),
        ]
        if calls:
            summary_fields.append(DetailField("AI 估算花费", f"¥{format_yuan_from_micros(known_micros)}"))
        if req.error_code:
            summary_fields.append(DetailField("诊断代码", req.error_code, mono=True))

        tech_fields: list[DetailField] = [
            DetailField("请求编号", f"#{req.pk}", mono=True),
            DetailField("策略口径", planning_stats.STRATEGIES.get(planning_stats.request_strategy(req), "历史策略未知")),
            DetailField("是否退化", "是" if detail.get("degraded") else "否"),
            DetailField("历史记录（不入正式分母）", "是" if req.is_legacy else "否"),
        ]
        if detail.get("first_pass_stage"):
            tech_fields.append(DetailField("首次可行阶段", str(detail["first_pass_stage"]), mono=True))
        if detail.get("final_source"):
            tech_fields.append(DetailField("最终方案来源", str(detail["final_source"]), mono=True))
        if run is not None:
            params = dict(run.params or {})
            counts = dict(run.counts or {})
            if run.snapshot_key:
                tech_fields.append(DetailField("快照指纹（前 12 位）", run.snapshot_key[:12], mono=True))
            if run.algorithm_version:
                tech_fields.append(DetailField("算法版本", run.algorithm_version, mono=True))
            tech_fields.append(DetailField("随机种子", str(run.seed), mono=True))
            if params.get("population") is not None:
                tech_fields.append(DetailField("GA 种群规模", str(params["population"]), mono=True))
            if params.get("max_generations") is not None:
                tech_fields.append(DetailField("GA 最大代数", str(params["max_generations"]), mono=True))
            if params.get("max_submissions") is not None:
                tech_fields.append(DetailField("GA 评价预算", str(params["max_submissions"]), mono=True))
            if counts:
                tech_fields.append(
                    DetailField(
                        "搜索采样计数",
                        f"提交 {counts.get('submissions', '—')} / 缓存命中 {counts.get('cache_hits', '—')} / 实际核算 {counts.get('calculations', '—')}",
                        mono=True,
                    )
                )
            if run.stop_reason:
                tech_fields.append(DetailField("停止原因", run.stop_reason, mono=True))
        if batch is not None:
            tech_fields.append(DetailField("模型标识", batch.model_id or "—", mono=True))
            if batch.prompt_version:
                tech_fields.append(DetailField("提示版本", batch.prompt_version, mono=True))
            tech_fields.append(DetailField("模型尝试 / 候选核算", f"{batch.attempts} / {batch.calculations}", mono=True))

        call_rows = tuple(
            {
                "source": call.source,
                "model_id": call.model_id or "—",
                "estimated_micros": call.estimated_micros,
                "settled_micros": call.settled_micros,
                "cost_basis": call.cost_basis or "—",
                "finish_reason": call.finish_reason or "—",
                "duration_ms": call.duration_ms,
            }
            for call in calls
        )

        rows.append(
            StatsRow(
                uid=f"single-{req.pk}",
                stream=STREAM_SINGLE,
                type_label="单日",
                created_at=req.created_at,
                created_at_display=timezone.localtime(req.created_at).strftime("%Y-%m-%d %H:%M:%S"),
                outcome_bucket=bucket,
                status_label=status_label,
                duration_ms=duration_ms,
                duration_display=format_duration_ms(duration_ms),
                summary_fields=tuple(summary_fields),
                tech_fields=tuple(tech_fields),
                call_rows=call_rows,
            )
        )

    return rows, {
        "total": len(rows),
        "formal_terminal": formal_terminal,
        "formal_passed": formal_passed,
        "durations": durations,
    }


def _collect_multiday_rows(start: datetime | None, end: datetime | None) -> tuple[list[StatsRow], dict]:
    qs = IdempotencyRecord.objects.filter(scope=management_metrics.MULTIDAY_SCOPE).order_by("-created_at", "-pk")
    qs = _apply_date_range(qs, "created_at", start, end)

    rows: list[StatsRow] = []
    formal_terminal = 0
    formal_passed = 0
    durations: list[float] = []

    for rec in qs:
        data = dict(rec.response_json or {})
        raw_status = str(data.get("status", "processing"))
        if raw_status == "passed":
            bucket = "passed"
        elif raw_status == "processing":
            bucket = "processing"
        else:
            bucket = "failed"
        status_label = management_metrics.LABELS.get(raw_status, "状态待核对")

        duration_ms = data.get("duration_ms") if raw_status != "processing" and _is_num(data.get("duration_ms")) else None
        if raw_status != "processing":
            formal_terminal += 1
            if raw_status == "passed":
                formal_passed += 1
        if duration_ms is not None:
            durations.append(float(duration_ms))

        summary_fields: list[DetailField] = [
            DetailField("记录类型", "跨日规划"),
            DetailField("处理结果", status_label),
            DetailField("生成耗时", format_duration_ms(duration_ms)),
            DetailField("行程天数", f"{data.get('days')} 天" if data.get("days") is not None else "—"),
        ]
        if raw_status == "passed":
            summary_fields.append(
                DetailField("游览天数", f"{data.get('active_days')} 天" if data.get("active_days") is not None else "—")
            )
            summary_fields.append(DetailField("是否采用", "已采用" if data.get("adopted") else "未采用"))
        elif data.get("message"):
            summary_fields.append(DetailField("提示说明", str(data["message"])))

        counts = dict(data.get("search_counts") or {})
        tech_fields: list[DetailField] = [
            DetailField("记录编号", f"#{rec.pk}", mono=True),
            DetailField("状态码", raw_status, mono=True),
        ]
        if data.get("error_code"):
            tech_fields.append(DetailField("错误码", str(data["error_code"]), mono=True))
        if data.get("stop_reason"):
            tech_fields.append(DetailField("停止原因", str(data["stop_reason"]), mono=True))
        if counts:
            tech_fields.append(
                DetailField(
                    "搜索采样计数",
                    f"提交 {counts.get('submissions', '—')} / 缓存命中 {counts.get('cache_hits', '—')} / 实际核算 {counts.get('calculations', '—')}",
                    mono=True,
                )
            )

        rows.append(
            StatsRow(
                uid=f"multiday-{rec.pk}",
                stream=STREAM_MULTIDAY,
                type_label="跨日",
                created_at=rec.created_at,
                created_at_display=timezone.localtime(rec.created_at).strftime("%Y-%m-%d %H:%M:%S"),
                outcome_bucket=bucket,
                status_label=status_label,
                duration_ms=duration_ms,
                duration_display=format_duration_ms(duration_ms),
                summary_fields=tuple(summary_fields),
                tech_fields=tuple(tech_fields),
                call_rows=(),
            )
        )

    return rows, {
        "total": len(rows),
        "formal_terminal": formal_terminal,
        "formal_passed": formal_passed,
        "durations": durations,
    }


def _collect_assistant_rows(start: datetime | None, end: datetime | None) -> tuple[list[StatsRow], dict]:
    qs = IdempotencyRecord.objects.filter(scope="assistant-deepseek").order_by("-created_at", "-pk")
    qs = _apply_date_range(qs, "created_at", start, end)
    records = list(qs)

    observations = {
        row.key: dict(row.response_json or {})
        for row in IdempotencyRecord.objects.filter(
            scope=management_metrics.ASSISTANT_SCOPE,
            key__in=[str(row.pk) for row in records],
        )
    }
    call_uids = [obs.get("call_uid", "") for obs in observations.values() if obs.get("call_uid")]
    ledgers_by_uid = {
        row.call_uid: row
        for row in AiLedger.objects.filter(call_uid__in=call_uids)
    }

    rows: list[StatsRow] = []
    formal_terminal = 0
    formal_passed = 0
    durations: list[float] = []

    for rec in records:
        obs = observations.get(str(rec.pk), {})
        resp_json = rec.response_json or {}
        error = str(obs.get("error") or resp_json.get("error") or "")
        if error:
            bucket = "failed"
            status_label = management_metrics.CHAT_ERRORS.get(error, "处理失败")
        elif resp_json:
            bucket = "passed"
            status_label = "已解析"
        else:
            bucket = "processing"
            status_label = "处理中"

        duration_ms = obs.get("duration_ms") if bucket != "processing" and _is_num(obs.get("duration_ms")) else None
        if bucket != "processing":
            formal_terminal += 1
            if bucket == "passed":
                formal_passed += 1
        if duration_ms is not None:
            durations.append(float(duration_ms))

        ledger = ledgers_by_uid.get(obs.get("call_uid", ""))
        summary_fields: list[DetailField] = [
            DetailField("记录类型", "AI 助手"),
            DetailField("处理结果", status_label),
            DetailField("响应耗时", format_duration_ms(duration_ms)),
            DetailField("模型名称", str(obs.get("model") or "—"), mono=bool(obs.get("model"))),
        ]
        if ledger is not None and ledger.settled_micros is not None:
            summary_fields.append(DetailField("单次估算花费", f"¥{format_yuan_from_micros(ledger.settled_micros)}"))

        tech_fields: list[DetailField] = [
            DetailField("记录编号", f"#{rec.pk}", mono=True),
        ]
        if error:
            tech_fields.append(DetailField("错误分类", error, mono=True))
        if obs.get("call_uid"):
            tech_fields.append(DetailField("调用标识（前 12 位）", str(obs["call_uid"])[:12], mono=True))
        if obs.get("input_bytes") is not None:
            tech_fields.append(DetailField("请求输入字节", str(obs["input_bytes"]), mono=True))
        if obs.get("history_messages_removed") is not None:
            tech_fields.append(DetailField("裁减历史消息", str(obs["history_messages_removed"]), mono=True))
        if ledger is not None:
            tech_fields.append(DetailField("账项状态", ledger.get_status_display()))
            tech_fields.append(DetailField("预留微元", str(ledger.reserved_micros), mono=True))
            tech_fields.append(
                DetailField(
                    "结算微元",
                    str(ledger.settled_micros) if ledger.settled_micros is not None else "未知",
                    mono=True,
                )
            )
            tech_fields.append(DetailField("费用口径", ledger.cost_basis or "—", mono=True))

        rows.append(
            StatsRow(
                uid=f"assistant-{rec.pk}",
                stream=STREAM_ASSISTANT,
                type_label="AI 助手",
                created_at=rec.created_at,
                created_at_display=timezone.localtime(rec.created_at).strftime("%Y-%m-%d %H:%M:%S"),
                outcome_bucket=bucket,
                status_label=status_label,
                duration_ms=duration_ms,
                duration_display=format_duration_ms(duration_ms),
                summary_fields=tuple(summary_fields),
                tech_fields=tuple(tech_fields),
                call_rows=(),
            )
        )

    return rows, {
        "total": len(rows),
        "formal_terminal": formal_terminal,
        "formal_passed": formal_passed,
        "durations": durations,
    }


def _build_ai_spend_summary(stream: str, start: datetime | None, end: datetime | None) -> dict:
    if stream == STREAM_MULTIDAY:
        return {
            "spent_yuan": "0.00",
            "spent_micros": 0,
            "settled_calls": 0,
            "unknown_calls": 0,
            "reserved_micros": 0,
            "note": "跨日规划不触发直接大模型调用",
        }

    if stream == STREAM_ALL and start is None and end is None:
        budget = AiBudget.current()
        settled_calls = AiLedger.objects.filter(status=AiLedgerStatus.SETTLED).count()
        unknown_calls = (
            AiLedger.objects.filter(status=AiLedgerStatus.SETTLED)
            .exclude(cost_basis="estimate")
            .count()
        )
        spent_micros = int(budget.spent_micros)
        return {
            "spent_yuan": format_yuan_from_micros(spent_micros),
            "spent_micros": spent_micros,
            "settled_calls": settled_calls,
            "unknown_calls": unknown_calls,
            "reserved_micros": int(budget.reserved_micros),
            "note": f"累计 {settled_calls} 次已结算调用（按用量估算）",
        }

    qs = AiLedger.objects.all()
    qs = _apply_date_range(qs, "created_at", start, end)
    if stream == STREAM_ASSISTANT:
        qs = qs.filter(stage="assistant-tools")
    elif stream == STREAM_SINGLE:
        qs = qs.exclude(stage="assistant-tools")

    ledgers = list(qs)
    settled = [row for row in ledgers if row.status == AiLedgerStatus.SETTLED]
    spent_micros = sum(int(row.settled_micros) for row in settled if row.settled_micros is not None)
    unknown_calls = sum(1 for row in settled if row.cost_basis != "estimate" or row.settled_micros is None)
    reserved_micros = sum(int(row.reserved_micros or 0) for row in ledgers if row.status == AiLedgerStatus.RESERVED)
    return {
        "spent_yuan": format_yuan_from_micros(spent_micros),
        "spent_micros": spent_micros,
        "settled_calls": len(settled),
        "unknown_calls": unknown_calls,
        "reserved_micros": reserved_micros,
        "note": f"筛选范围内 {len(settled)} 次已结算调用（按用量估算）",
    }


def _build_top_rankings(start: datetime | None, end: datetime | None) -> tuple[list[dict], list[dict]]:
    real_attractions = {
        place.code: place.name
        for place in Place.objects.filter(is_synthetic=False, kind=PlaceKind.ATTRACTION).only("code", "name")
    }
    place_counts: Counter[str] = Counter()

    pv_qs = _apply_date_range(PlanVersion.objects.only("order", "created_at"), "created_at", start, end)
    for pv in pv_qs:
        for code in pv.order or ():
            if code in real_attractions:
                place_counts[code] += 1

    md_qs = _apply_date_range(
        MultiDayPlan.objects.only("days", "conditions", "created_at"), "created_at", start, end
    )
    tag_counts: Counter[str] = Counter()
    for md in md_qs:
        for day in md.days or ():
            for code in day.get("order") or ():
                if code in real_attractions:
                    place_counts[code] += 1
        for tag_key in (md.conditions or {}).get("interest_tags") or ():
            clean_tag = str(tag_key or "").strip()
            if clean_tag:
                tag_counts[clean_tag] += 1

    cv_qs = _apply_date_range(ConditionVersion.objects.only("interest_tags", "confirmed_at"), "confirmed_at", start, end)
    for cv in cv_qs:
        for tag_key in cv.interest_tags or ():
            clean_tag = str(tag_key or "").strip()
            if clean_tag:
                tag_counts[clean_tag] += 1

    sorted_places = sorted(
        place_counts.items(),
        key=lambda item: (-item[1], real_attractions[item[0]]),
    )[:5]
    max_place = sorted_places[0][1] if sorted_places else 1
    top_places = [
        {
            "rank": index,
            "code": code,
            "name": real_attractions[code],
            "count": count,
            "percent": round(count * 100 / max_place) if max_place else 0,
        }
        for index, (code, count) in enumerate(sorted_places, start=1)
    ]

    tag_names = {tag.slug: tag.name for tag in Tag.objects.only("slug", "name")}
    sorted_tags = sorted(
        tag_counts.items(),
        key=lambda item: (-item[1], tag_names.get(item[0], item[0])),
    )[:5]
    max_tag = sorted_tags[0][1] if sorted_tags else 1
    top_tags = [
        {
            "rank": index,
            "slug": slug,
            "name": tag_names.get(slug, slug),
            "count": count,
            "percent": round(count * 100 / max_tag) if max_tag else 0,
        }
        for index, (slug, count) in enumerate(sorted_tags, start=1)
    ]

    return top_places, top_tags


def build_stats_context(
    *,
    stream: str = STREAM_ALL,
    date_from: str = "",
    date_to: str = "",
    outcome: str = "all",
    page_number: int | str | None = None,
    page_size: int = DEFAULT_STATS_PAGE_SIZE,
) -> dict:
    clean_stream, clean_from, clean_to, clean_outcome = normalize_stats_filters(
        stream=stream,
        date_from=date_from,
        date_to=date_to,
        outcome=outcome,
    )
    start, _ = planning_stats.shanghai_day_range(clean_from)
    _, end = planning_stats.shanghai_day_range(clean_to)

    all_rows: list[StatsRow] = []
    total_count = 0
    formal_terminal_count = 0
    passed_count = 0
    all_durations: list[float] = []
    counts_by_type = {STREAM_SINGLE: 0, STREAM_MULTIDAY: 0, STREAM_ASSISTANT: 0}

    if clean_stream in (STREAM_ALL, STREAM_SINGLE):
        single_rows, single_meta = _collect_single_rows(start, end)
        all_rows.extend(single_rows)
        counts_by_type[STREAM_SINGLE] = single_meta["total"]
        total_count += single_meta["total"]
        formal_terminal_count += single_meta["formal_terminal"]
        passed_count += single_meta["formal_passed"]
        all_durations.extend(single_meta["durations"])

    if clean_stream in (STREAM_ALL, STREAM_MULTIDAY):
        md_rows, md_meta = _collect_multiday_rows(start, end)
        all_rows.extend(md_rows)
        counts_by_type[STREAM_MULTIDAY] = md_meta["total"]
        total_count += md_meta["total"]
        formal_terminal_count += md_meta["formal_terminal"]
        passed_count += md_meta["formal_passed"]
        all_durations.extend(md_meta["durations"])

    if clean_stream in (STREAM_ALL, STREAM_ASSISTANT):
        asst_rows, asst_meta = _collect_assistant_rows(start, end)
        all_rows.extend(asst_rows)
        counts_by_type[STREAM_ASSISTANT] = asst_meta["total"]
        total_count += asst_meta["total"]
        formal_terminal_count += asst_meta["formal_terminal"]
        passed_count += asst_meta["formal_passed"]
        all_durations.extend(asst_meta["durations"])

    all_rows.sort(key=lambda item: (item.created_at, item.uid), reverse=True)

    pass_rate = (passed_count / formal_terminal_count) if formal_terminal_count else None
    avg_duration_ms = round(sum(all_durations) / len(all_durations)) if all_durations else None
    ai_spend = _build_ai_spend_summary(clean_stream, start, end)

    if clean_outcome == "passed":
        filtered_rows = [row for row in all_rows if row.outcome_bucket == "passed"]
    elif clean_outcome == "failed":
        filtered_rows = [row for row in all_rows if row.outcome_bucket == "failed"]
    else:
        filtered_rows = all_rows

    page_obj = Paginator(filtered_rows, page_size).get_page(page_number)

    stream_tabs = [
        {
            "key": key,
            "label": label,
            "active": clean_stream == key,
            "query_string": build_stats_query_string(
                stream=key,
                date_from=clean_from,
                date_to=clean_to,
                outcome=clean_outcome,
            ),
        }
        for key, label in STREAM_OPTIONS
    ]

    top_places, top_tags = _build_top_rankings(start, end)

    filter_query = build_stats_query_string(
        stream=clean_stream,
        date_from=clean_from,
        date_to=clean_to,
        outcome=clean_outcome,
    )
    prev_query = (
        build_stats_query_string(
            stream=clean_stream,
            date_from=clean_from,
            date_to=clean_to,
            outcome=clean_outcome,
            page=page_obj.previous_page_number(),
        )
        if page_obj.has_previous()
        else ""
    )
    next_query = (
        build_stats_query_string(
            stream=clean_stream,
            date_from=clean_from,
            date_to=clean_to,
            outcome=clean_outcome,
            page=page_obj.next_page_number(),
        )
        if page_obj.has_next()
        else ""
    )

    return {
        "kpis": {
            "total_count": total_count,
            "formal_terminal_count": formal_terminal_count,
            "passed_count": passed_count,
            "pass_rate": pass_rate,
            "pass_rate_display": f"{pass_rate:.1%}" if pass_rate is not None else "不适用",
            "avg_duration_ms": avg_duration_ms,
            "avg_duration_display": format_duration_ms(avg_duration_ms),
            "duration_samples": len(all_durations),
            "ai_spend_yuan": ai_spend["spent_yuan"],
            "ai_spend_note": ai_spend["note"],
            "counts_by_type": counts_by_type,
        },
        "top_places": top_places,
        "top_tags": top_tags,
        "stream_tabs": stream_tabs,
        "filters": {
            "stream": clean_stream,
            "date_from": clean_from,
            "date_to": clean_to,
            "outcome": clean_outcome,
            "outcome_options": OUTCOME_OPTIONS,
            "has_active_filters": bool(clean_stream != STREAM_ALL or clean_from or clean_to or clean_outcome != "all"),
        },
        "rows": list(page_obj.object_list),
        "page_obj": page_obj,
        "total_unfiltered_rows": len(all_rows),
        "filter_query": filter_query,
        "prev_query": prev_query,
        "next_query": next_query,
    }
