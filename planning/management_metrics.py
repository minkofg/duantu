"""Read-only management summaries for cross-day requests and assistant calls.

These streams are separate from the existing single-day generation denominator.
Only operational metadata is stored here, never conversation or route contents.
"""

from statistics import mean

from django.core.paginator import Paginator
from django.utils import timezone

from .errors import DomainError
from .idempotency import payload_hash
from .models import AiBudget, AiLedger, IdempotencyRecord, MultiDayPlan

MULTIDAY_SCOPE = "multiday-metrics"
ASSISTANT_SCOPE = "assistant-metrics"
LABELS = {
    "processing": "处理中", "passed": "生成成功", "input_error": "资料或条件不足",
    "system_error": "系统异常", "no_feasible": "未找到可行路线",
}
CHAT_ERRORS = {
    "unavailable": "接口不可用", "budget": "预算不足", "invalid_tool": "回复格式无效",
    "input_too_large": "请求容量超限", "system_error": "处理异常",
}
MULTIDAY_RESULTS = (("passed", "生成成功"), ("failed", "全部未生成"),
                    ("input_error", "资料或条件不足"), ("no_feasible", "未找到可行路线"),
                    ("system_error", "系统异常"), ("processing", "处理中"))
ASSISTANT_RESULTS = (("passed", "已解析"), ("failed", "处理失败"), ("processing", "处理中"))


def _request_page(rows, *, status, error, page, assistant=False):
    choices = ASSISTANT_RESULTS if assistant else MULTIDAY_RESULTS
    status = status if status in dict(choices) else ""
    errors = tuple(CHAT_ERRORS.items()) if assistant else tuple(sorted({
        row["error_code"]: f'{row["label"]} ({row["error_code"]})' for row in rows if row.get("error_code")
    }.items()))
    error = error if error in dict(errors) else ""
    matching = [row for row in rows if
                (not status or (row["status"] not in {"passed", "processing"} if status == "failed" else row["status"] == status))
                and (not error or row.get("error_code") == error)]
    result = Paginator(matching, 50).get_page(page)
    return {"rows": result.object_list, "page": result, "record_total": len(matching),
            "status_filter": status, "error_filter": error, "result_choices": choices, "error_choices": errors}


def start_multiday(*, owner, request_key, payload):
    # Use the existing idempotency digest: failed requests may legitimately be
    # edited and retried with the same form key before a plan has been saved.
    key = payload_hash({"request_key": request_key, "payload": payload})
    metadata = {
        "status": "processing",
        "days": (payload["end_date"] - payload["start_date"]).days + 1,
        "candidate_count": len(payload["candidates"]),
    }
    row, created = IdempotencyRecord.objects.get_or_create(
        owner=owner, scope=MULTIDAY_SCOPE, key=key,
        defaults={"payload_hash": key, "response_json": metadata},
    )
    if not created:
        IdempotencyRecord.objects.filter(pk=row.pk).exclude(response_json__status="passed").update(
            response_json=metadata,
        )
    return row, metadata


def finish_multiday(row, metadata, *, duration_ms, plan=None, error=None):
    detail = {**metadata, "duration_ms": duration_ms}
    if plan is not None:
        detail.update(
            status="passed", plan_id=plan.pk, adopted=False,
            active_days=sum(bool(day["order"]) for day in plan.days),
            stop_reason=plan.conditions.get("stop_reason", ""),
            search_counts=plan.conditions.get("search_counts", {}),
        )
    else:
        status = "input_error" if isinstance(error, DomainError) else "system_error"
        if isinstance(error, DomainError) and str(error).startswith("暂未找到"):
            status = "no_feasible"
        detail.update(status=status, error_code=getattr(error, "code", type(error).__name__))
        detail["message"] = str(error)[:200] if isinstance(error, DomainError) else "生成过程中发生异常。"
    # A delayed duplicate failure must never replace the successful saved plan.
    IdempotencyRecord.objects.filter(pk=row.pk).exclude(response_json__status="passed").update(response_json=detail)


def mark_multiday_adopted(plan):
    for row in IdempotencyRecord.objects.filter(scope=MULTIDAY_SCOPE, response_json__plan_id=plan.pk):
        before = row.response_json
        IdempotencyRecord.objects.filter(pk=row.pk, response_json=before).update(response_json={
            **before, "adopted": True, "adopted_at": timezone.now().isoformat(),
        })


def record_assistant(record, response, *, duration_ms, observation):
    detail = {
        "duration_ms": duration_ms, "error": response.get("error", ""),
        "call_uid": observation.get("call_uid", ""), "model": observation.get("model", ""),
        "input_bytes": observation.get("input_bytes"),
        "history_messages_removed": observation.get("history_messages_removed"),
    }
    IdempotencyRecord.objects.update_or_create(
        owner=record.owner, scope=ASSISTANT_SCOPE, key=str(record.pk),
        defaults={"payload_hash": record.payload_hash, "response_json": detail},
    )


def _during(query, date_from, date_to):
    from .stats_services import shanghai_day_range

    start, _ = shanghai_day_range(date_from)
    _, end = shanghai_day_range(date_to)
    if start is not None:
        query = query.filter(created_at__gte=start)
    if end is not None:
        query = query.filter(created_at__lt=end)
    return query


def _created(row):
    return timezone.localtime(row.created_at).strftime("%Y-%m-%d %H:%M:%S")


def multiday_summary(*, date_from="", date_to="", status="", error="", page=1):
    status_filter, error_filter = status, error
    records = list(_during(IdempotencyRecord.objects.filter(scope=MULTIDAY_SCOPE), date_from, date_to)
                   .order_by("-created_at", "-pk"))
    plans = _during(MultiDayPlan.objects.all(), date_from, date_to)
    terminal = [row for row in records if row.response_json.get("status") != "processing"]
    passed = [row for row in terminal if row.response_json.get("status") == "passed"]
    durations = [row.response_json["duration_ms"] for row in terminal if row.response_json.get("duration_ms") is not None]
    rows = []
    for row in records:
        data = row.response_json
        status = data.get("status", "processing")
        rows.append({
            "id": row.pk, "created_at": _created(row), "status": status,
            "label": LABELS.get(status, "状态待核对"), "days": data.get("days"),
            "active_days": data.get("active_days"), "duration_ms": data.get("duration_ms"),
            "adopted": data.get("adopted", False), "error_code": data.get("error_code", ""),
            "message": data.get("message", ""), "counts": data.get("search_counts", {}),
            "stop_reason": data.get("stop_reason", ""),
        })
    return {
        "total": len(records), "passed": len(passed), "failed": len(terminal) - len(passed),
        "processing": len(records) - len(terminal),
        "pass_rate": len(passed) / len(terminal) if terminal else None,
        "duration_ms": round(mean(durations)) if durations else None,
        "adopted": sum(bool(row.response_json.get("adopted")) for row in passed),
        "saved_plans": plans.count(), "saved_adopted": plans.filter(adopted_at__isnull=False).count(),
        "collection_started": _created(records[-1]) if records else "",
        **_request_page(rows, status=status_filter, error=error_filter, page=page),
    }


def assistant_summary(*, date_from="", date_to="", status="", error="", page=1):
    status_filter, error_filter = status, error
    query = _during(IdempotencyRecord.objects.filter(scope="assistant-deepseek"), date_from, date_to)
    records = list(query.order_by("-created_at", "-pk"))
    observations = {
        row.key: row.response_json for row in IdempotencyRecord.objects.filter(
            scope=ASSISTANT_SCOPE, key__in=[str(row.pk) for row in records],
        )
    }
    rows, passed, failed, processing, durations = [], 0, 0, 0, []
    for row in records:
        observation = observations.get(str(row.pk), {})
        error = observation.get("error") or row.response_json.get("error", "")
        status = "system_error" if error else "passed" if row.response_json else "processing"
        if status == "passed":
            passed += 1
        elif status == "processing":
            processing += 1
        else:
            failed += 1
        if observation.get("duration_ms") is not None:
            durations.append(observation["duration_ms"])
        rows.append({
                "id": row.pk, "created_at": _created(row), "status": status, "error_code": error,
                "label": CHAT_ERRORS.get(error, "处理失败") if error else "已解析" if row.response_json else "处理中",
                "duration_ms": observation.get("duration_ms"), "model": observation.get("model", ""),
            })

    ledgers = list(_during(AiLedger.objects.filter(stage="assistant-tools"), date_from, date_to))
    settled = [row for row in ledgers if row.status == "settled"]
    known = [row for row in settled if row.settled_micros is not None and row.cost_basis == "estimate"]
    unknown = [row for row in settled if row.settled_micros is None or row.cost_basis != "estimate"]
    reserved = [row for row in ledgers if row.status == "reserved"]
    budget = AiBudget.objects.first()
    return {
        "total": len(records), "passed": passed, "failed": failed, "processing": processing,
        "duration_ms": round(mean(durations)) if durations else None,
        "calls": len(ledgers), "released": sum(row.status == "void" for row in ledgers),
        "known_micros": sum(row.settled_micros for row in known), "unknown_calls": len(unknown),
        "reserved_micros": sum(row.reserved_micros for row in [*unknown, *reserved]),
        "budget_remaining": max(0, budget.budget_micros - budget.spent_micros - budget.reserved_micros) if budget else None,
        "budget_reserved": budget.reserved_micros if budget else None,
        **_request_page(rows, status=status_filter, error=error_filter, page=page, assistant=True),
    }
