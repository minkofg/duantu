"""管理员统计视图：请求级生成统计与摘要回查。

- 只允许 staff 访问；普通用户 403；
- 图表与表格数据全部来自真实查询，不预填示例成绩；
- 摘要回查只给必要摘要，不展开他人完整对话/执行记录/密钥。
"""

from __future__ import annotations

from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import render

from . import management_metrics, request_log, stats_services
from .models import GenerationSource, PlanMode


@staff_member_required
def stats_dashboard(request):
    section = request.GET.get("section", "generation")
    if section not in {"generation", "multiday", "assistant"}:
        section = "generation"
    filters = {
        "date_from": request.GET.get("date_from") or "",
        "date_to": request.GET.get("date_to") or "",
        "mode": request.GET.get("mode") or "",
        "source": request.GET.get("source") or "",
        "outcome": request.GET.get("outcome") or "",
        "degraded": request.GET.get("degraded") or "",
        "strategy": request.GET.get("strategy") or "",
    }
    rows = stats_services.filter_requests(**filters)
    summary = stats_services.summarise(rows)
    section_links = []
    for key, label in (("generation", "单日与剩余规划"), ("multiday", "跨日规划"), ("assistant", "AI 助手")):
        query = request.GET.copy()
        query["section"] = key
        for name in ("metrics_page", "metric_status", "metric_error"):
            query.pop(name, None)
        section_links.append({"label": label, "url": "?" + query.urlencode(), "current": section == key})
    metrics = None
    if section != "generation":
        summarise = management_metrics.multiday_summary if section == "multiday" else management_metrics.assistant_summary
        metrics = summarise(date_from=filters["date_from"], date_to=filters["date_to"],
                            status=request.GET.get("metric_status", ""), error=request.GET.get("metric_error", ""),
                            page=request.GET.get("metrics_page", 1))
        query = request.GET.copy()
        query.pop("metrics_page", None)
        metrics["page_query"] = query.urlencode()
    return render(
        request,
        "planning/stats_dashboard.html",
        {
            "filters": filters,
            "section": section, "section_links": section_links, "metrics": metrics,
            "strategies": stats_services.STRATEGIES.items(),
            "summary": summary,
            "rows": [stats_services.row_view(row) for row in rows[:200]],
            "modes": PlanMode.choices,
            "sources": GenerationSource.choices,
            "outcomes": [(item, item) for item in request_log.TERMINAL_OUTCOMES]
            + [(request_log.OUTCOME_PROCESSING, request_log.OUTCOME_PROCESSING)],
            "chart": _chart(summary),
        },
    )


@staff_member_required
def request_summary(request, request_id: int):
    from .models import GenerationRequest

    row = GenerationRequest.objects.filter(pk=request_id).first()
    if row is None:
        from django.http import Http404

        raise Http404("生成请求不存在。")
    return render(
        request,
        "planning/request_summary.html",
        {"lookup": stats_services.summary_lookup(row)},
    )


def _chart(summary: dict) -> dict:
    """按真实查询结果给出通过/未通过数量，不预填任何示例值。"""

    passed = summary["passed"]
    failed = summary["terminal"] - passed
    return {
        "labels": ["校验通过", "未通过"],
        "values": [passed, failed],
        "has_data": summary["terminal"] > 0,
        "note": "" if summary["terminal"] else "该筛选组没有已结束的生成请求，图表不适用。",
    }
