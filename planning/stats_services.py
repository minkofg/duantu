"""请求级统计与摘要回查（D11）。

口径：
- 分母是**同筛选组全部已结束**的生成请求；`processing` 单列；
- 零分母显示**不适用**（`None`），未知不填 0；
- 金额分开「已知估算合计 / 未知数量 / 保守占用」，**不用 SQL SUM 忽略 NULL 后称总实际费用**；
- 图表数据来自真实查询，不预填示例成绩，不把兴趣分称满意度。
"""

from __future__ import annotations

from datetime import datetime, time, timedelta

from django.utils import timezone

from .models import (
    AiBatch,
    AiBatchStatus,
    AiCall,
    GenerationRequest,
    GenerationSource,
    SearchRun,
)
from . import request_log

#: 已结束的终态（分母）
TERMINAL = set(request_log.TERMINAL_OUTCOMES)


def shanghai_day_range(date_text: str | None) -> tuple[datetime | None, datetime | None]:
    """按上海时区把 `YYYY-MM-DD` 转成 UTC 区间；空值表示不筛。"""

    text = str(date_text or "").strip()
    if not text:
        return None, None
    try:
        day = datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None, None
    start = timezone.make_aware(datetime.combine(day, time.min), timezone.get_current_timezone())
    end = start + timedelta(days=1)
    return start, end


def filter_requests(
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    mode: str | None = None,
    source: str | None = None,
    outcome: str | None = None,
    degraded: str | None = None,
    owner=None,
    strategy: str | None = None,
):
    query = GenerationRequest.objects.all()
    if owner is not None:
        query = query.filter(owner=owner)
    start, _ = shanghai_day_range(date_from)
    _, end = shanghai_day_range(date_to)
    if start is not None:
        query = query.filter(created_at__gte=start)
    if end is not None:
        query = query.filter(created_at__lt=end)
    if mode:
        query = query.filter(mode=mode)
    if source:
        query = query.filter(source=source)
    if strategy:
        ids = [row.pk for row in query.select_related("search_run", "ai_batch") if request_strategy(row) == strategy]
        query = query.filter(pk__in=ids)
    if outcome:
        query = query.filter(status=outcome)
    if degraded in {"yes", "no"}:
        rows = [row.pk for row in query if bool((row.detail or {}).get("degraded")) == (degraded == "yes")]
        query = query.filter(pk__in=rows) if rows else query.none()
    return query.order_by("-created_at", "-id")


def summarise(rows) -> dict:
    """按筛选组给出计数、通过率与金额拆分。

    正式通过率的**分母只包含可保证完整采集的请求**（`source != legacy`）。
    `legacy` 是历史回填记录、覆盖不完整，只按「参考历史」单列数量与结果，
    **不并入**正式通过率；整组只有 legacy 时正式通过率显示不适用。
    """

    rows = list(rows)
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.status] = counts.get(row.status, 0) + 1
    terminal = [row for row in rows if row.status in TERMINAL]
    formal_terminal = [row for row in terminal if row.source != GenerationSource.LEGACY]
    formal_passed = [row for row in formal_terminal if row.status == request_log.OUTCOME_PASSED]
    legacy_rows = [row for row in rows if row.source == GenerationSource.LEGACY]
    legacy_terminal = [row for row in legacy_rows if row.status in TERMINAL]
    legacy_passed = [row for row in legacy_terminal if row.status == request_log.OUTCOME_PASSED]
    processing = counts.get(request_log.OUTCOME_PROCESSING, 0)
    degraded = [row for row in formal_terminal if (row.detail or {}).get("degraded")]

    money = _money_split(formal_terminal)
    denominator = len(formal_terminal)

    return {
        "total": len(rows),
        "terminal": len(terminal),
        "formal_terminal": denominator,
        "processing": processing,
        "counts": counts,
        "passed": len(formal_passed),
        # 零分母显示不适用（None），未知不填 0
        "pass_rate": (len(formal_passed) / denominator) if denominator else None,
        "pass_rate_note": "" if denominator else "不适用（该筛选组没有可保证完整采集的已结束生成请求）",
        "degraded": len(degraded),
        "legacy": len(legacy_rows),
        "legacy_terminal": len(legacy_terminal),
        "legacy_passed": len(legacy_passed),
        # 历史记录的结果只作参考，不参与正式通过率
        "legacy_pass_rate": (len(legacy_passed) / len(legacy_terminal)) if legacy_terminal else None,
        "legacy_note": (
            "历史记录（legacy）覆盖不完整，只作参考，不并入正式通过率。" if legacy_rows else ""
        ),
        "money": money,
        "route_metrics": route_metrics(formal_passed),
        "route_metrics_by_mode": {mode: route_metrics([row for row in formal_passed if row.mode == mode]) for mode in ("initial", "remaining")},
    }


def _money_split(rows) -> dict:
    """金额三分：已知估算合计 / 未知数量 / 保守占用；NULL 不参与求和。"""

    known_total = 0
    unknown_count = 0
    reserved_total = 0
    for row in rows:
        run = row.search_run
        batch = row.ai_batch
        if batch is None:
            continue
        for call in batch.calls.all():
            if call.settled_micros is None:
                unknown_count += 1
                reserved_total += int(call.estimated_micros or 0)
            elif call.cost_basis == "estimate":
                known_total += int(call.settled_micros)
            else:
                reserved_total += int(call.estimated_micros or 0)
    return {
        "known_estimate_micros": known_total,
        "unknown_calls": unknown_count,
        "reserved_micros": reserved_total,
        "note": "已知为 usage 价表估算合计；未知用量单列；保守占用不是账户实扣。",
    }


def row_view(row: GenerationRequest) -> dict:
    """统计列表的一行（只必要摘要，不展开私人对话/执行记录）。"""

    detail = dict(row.detail or {})
    return {
        "id": row.pk,
        "strategy": STRATEGIES.get(request_strategy(row), "历史策略未知"),
        "created_at": timezone.localtime(row.created_at).strftime("%Y-%m-%d %H:%M:%S"),
        "mode": row.get_mode_display(),
        "source": row.get_source_display(),
        "source_code": row.source,
        "status": row.get_status_display(),
        "status_code": row.status,
        "error_code": row.error_code,
        "degraded": bool(detail.get("degraded")),
        "first_pass_stage": detail.get("first_pass_stage", ""),
        "final_source": detail.get("final_source", ""),
        "stop_reason": detail.get("stop_reason", ""),
        "search_run_id": row.search_run_id,
        "ai_batch_id": row.ai_batch_id,
        "legacy": row.is_legacy,
    }


def summary_lookup(row: GenerationRequest) -> dict:
    """摘要回查：版本、种子、参数、计数、停止原因、阶段耗时、来源与费用口径。"""

    run: SearchRun | None = row.search_run
    batch: AiBatch | None = row.ai_batch
    detail = dict(row.detail or {})
    counts = {}
    if run is not None:
        counts = dict(run.counts or {})
    calls = list(batch.calls.all()) if batch is not None else []
    return {
        "request": row_view(row),
        "route": route_values(row) if row.status == request_log.OUTCOME_PASSED else {},
        "search": {
            "seed": run.seed if run else None,
            "algorithm_version": run.algorithm_version if run else "",
            "params": dict(run.params or {}) if run else {},
            "stop_reason": run.stop_reason if run else "",
            "counts": counts,
            "duration_ms": run.duration_ms if run else None,
            "snapshot_key": (run.snapshot_key[:12] if run else ""),
        },
        "ai": {
            "model_id": batch.model_id if batch else "",
            "prompt_version": batch.prompt_version if batch else "",
            "attempts": batch.attempts if batch else 0,
            "calculations": batch.calculations if batch else 0,
            "first_pass_stage": batch.first_pass_stage if batch else "",
            "degradation_reason": batch.degradation_reason if batch else "",
            "timing": dict(batch.timing or {}) if batch else {},
            "seed_routes": len((batch.input_snapshot or {}).get("seed_routes") or []) if batch else 0,
            "seed_sources": list((batch.input_snapshot or {}).get("seed_sources") or []) if batch else [],
        },
        "calls": [
            {
                "source": call.source,
                "model_id": call.model_id,
                "usage": dict(call.usage or {}),
                "estimated_micros": call.estimated_micros,
                "settled_micros": call.settled_micros,
                "cost_basis": call.cost_basis,
                "finish_reason": call.finish_reason,
                "duration_ms": call.duration_ms,
                "status": call.status,
            }
            for call in calls
        ],
        "flags": {
            "live_calls": sum(1 for call in calls if call.source == "live"),
            "mock_calls": sum(1 for call in calls if call.source == "mock"),
            "replayed": bool(detail.get("replayed")),
            "degraded": bool(detail.get("degraded")),
            "legacy": row.is_legacy,
        },
        "note": "只展示必要摘要：不展开完整对话、实际执行记录或任何密钥。",
    }


def degraded_from_batch(batch: AiBatch | None) -> bool:
    return bool(batch is not None and batch.status == AiBatchStatus.DEGRADED)


__all__ = [
    "TERMINAL",
    "degraded_from_batch",
    "filter_requests",
    "row_view",
    "shanghai_day_range",
    "summarise",
    "summary_lookup",
]


STRATEGIES = {'ai_ga': 'AI初始化GA', 'ga': '纯遗传算法', 'ai_candidate': 'AI候选评价', 'unknown': '历史策略未知'}
def request_strategy(row):
    explicit = (row.detail or {}).get('strategy')
    if explicit in STRATEGIES and explicit != 'unknown':return explicit
    if row.ai_batch_id:return 'ai_ga' if row.search_run_id else 'ai_candidate'
    if row.search_run_id:return 'ga'
    return 'unknown'

def route_values(row):
    run = row.search_run
    if run is None:return {}
    payload = run.best_result or {}
    quality = payload.get('summary') or {}
    timing = (row.ai_batch.timing or {}) if row.ai_batch_id else {}
    return {'ticket_cents': payload.get('cumulative_ticket_cents'), 'interest_score': quality.get('interest_score'),
        'planned_count': quality.get('planned_count'), 'drive_seconds': quality.get('drive_seconds'), 'search_ms': run.duration_ms, 'model_ms':timing.get('model_ms'), 'candidate_calc_ms':timing.get('candidate_calc_ms'), 'total_ms':timing.get('total_ms')}

def route_metrics(rows):
    import statistics
    rows=list(rows)
    result={'count':len(rows),'fields':[]}
    labels={'ticket_cents':'累计门票（分）','interest_score':'兴趣匹配分','planned_count':'景点数','drive_seconds':'交通（秒）','search_ms':'搜索（毫秒）','model_ms':'模型生成（毫秒）','candidate_calc_ms':'候选核算（毫秒）','total_ms':'端到端（毫秒）'}
    for key,label in labels.items():
        values=[route_values(row).get(key) for row in rows]
        known=[v for v in values if isinstance(v,(int,float)) and not isinstance(v,bool)]
        result['fields'].append({'key':key,'label':label,'n':len(known),'missing':len(values)-len(known),
            'min':min(known) if known else None,'max':max(known) if known else None,
            'mean':round(statistics.mean(known),3) if known else None,'median':statistics.median(known) if known else None})
    return result
