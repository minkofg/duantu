"""Presentation data for the existing management screens."""

from decimal import Decimal, InvalidOperation
from statistics import mean

from django import template
from django.contrib import admin
from django.db.models import Count, Q

from catalog.models import Place
from planning.models import GenerationOutcome

register = template.Library()

HIGH_FREQUENCY = {
    ("catalog", "Place"): "景点与起点",
    ("catalog", "Tag"): "兴趣标签",
    ("sharing", "PublicRoute"): "公开路线审核",
    ("sharing", "PublicRouteComment"): "公开评论审核",
    ("sharing", "ReviewLog"): "审核日志",
}
STOP_LABELS = {
    "budget_exhausted": "达到评价预算上限",
    "generations_exhausted": "达到最大代数",
    "wall_clock_exhausted": "达到运行时限",
    "population_exhausted": "评价预算不足以完成初始种群",
}
ERROR_LABELS = {
    "BUDGET_EXCEEDED": "超过门票预算",
    "NO_FEASIBLE": "预算内未发现可行解",
}


@register.simple_tag(takes_context=True)
def management_menu(context):
    """Use Django's permission-filtered app list for every navigation link."""
    request = context["request"]
    apps = context.get("available_apps")
    if apps is None:
        apps = admin.site.get_app_list(request)
    high = {}
    advanced = []
    destinations = {}
    for app in apps:
        label = app["app_label"]
        remaining = []
        for model in app["models"]:
            key = (label, model["object_name"])
            if key in HIGH_FREQUENCY and model["admin_url"]:
                high[key] = {
                    "name": HIGH_FREQUENCY[key],
                    "url": model["admin_url"],
                    "current": request.path.startswith(model["admin_url"]),
                }
            else:
                remaining.append(model)
        if remaining:
            advanced.append({**app, "models": remaining})
        if label in {"catalog", "sharing"}:
            names = ("Place", "Tag") if label == "catalog" else ("PublicRoute", "PublicRouteComment", "ReviewLog")
            destinations[label] = next(
                (high[label, name]["url"] for name in names if (label, name) in high),
                app["app_url"],
            )
    return {
        "high": [high[key] for key in HIGH_FREQUENCY if key in high],
        "advanced": advanced,
        "catalog_url": destinations.get("catalog", ""),
        "sharing_url": destinations.get("sharing", ""),
    }


@register.simple_tag
def catalog_task_counts(queryset=None):
    places = Place.objects.all() if queryset is None else queryset
    return places.aggregate(
        attractions=Count("pk", filter=Q(kind="attraction", is_synthetic=False)),
        origins=Count("pk", filter=Q(kind="origin", is_synthetic=False)),
    )


@register.simple_tag
def place_shortcuts(changelist):
    counts = catalog_task_counts(changelist.root_queryset)
    variants = (
        ("全部节点", None, None, None),
        ("仅看真实景点", "attraction", "0", counts["attractions"]),
        ("仅看预设起点", "origin", "0", counts["origins"]),
        ("合成测试数据", None, "1", None),
    )
    names = ("kind__exact", "is_synthetic__exact")
    return [
        {
            "label": label,
            "count": count,
            "query": changelist.get_query_string(dict(zip(names, (kind, synthetic)))),
            "current": tuple(changelist.params.get(name) for name in names) == (kind, synthetic),
        }
        for label, kind, synthetic, count in variants
    ]


@register.filter
def outcome_label(code):
    return GenerationOutcome(code).label if code in GenerationOutcome.values else code


@register.simple_tag
def place_reference_shortcuts(changelist):
    from catalog.admin_reference import REFERENCE_CHOICES

    return [{"label": label, "query": changelist.get_query_string({"reference_state": key}),
             "current": changelist.params.get("reference_state", "") == key}
            for key, label in (("", "全部参考状态"), *REFERENCE_CHOICES[:3])]


@register.filter
def stop_label(code):
    return STOP_LABELS.get(code, code)


@register.filter
def management_error_label(code):
    return ERROR_LABELS.get(code, "")


@register.filter
def management_percent(value):
    return f"{value:.1%}" if value is not None else "—"


def _compact(number):
    return format(number, "f").rstrip("0").rstrip(".") if number % 1 else str(int(number))


@register.filter
def management_unit(value, unit):
    if value is None or isinstance(value, bool):
        return ""
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return ""
    if not number.is_finite() or number < 0:
        return ""
    if unit == "ticket_cents":
        return f"¥{number / 100:.2f}"
    if unit == "micros":
        return "¥" + _compact(number / 1_000_000)
    if unit == "seconds":
        minutes, seconds = divmod(number, 60)
        return f"{int(minutes)}分{_compact(seconds)}秒" if minutes else f"{_compact(seconds)}秒"
    if unit == "milliseconds":
        return f"{_compact(number / 1000)}秒"
    return ""


@register.filter
def metric_unit(key):
    if key == "ticket_cents":
        return key
    if key == "drive_seconds":
        return "seconds"
    if key in {"search_ms", "model_ms", "candidate_calc_ms", "total_ms"}:
        return "milliseconds"
    return ""


@register.simple_tag
def experiment_group_comparison(rows):
    """Summarise the already-filtered display rows without updating saved statistics."""
    groups = {"random": [], "fixture": []}
    for row in rows:
        if row.get("group") in groups:
            groups[row["group"]].append(row)
    results = []
    for key, label in (("random", "A组·纯GA"), ("fixture", "B组·AI初始化")):
        group = groups[key]
        times = [(row.get("timing") or {}).get("search_ms") for row in group]
        times = [value for value in times if type(value) in (int, float)]
        passed = sum(row.get("formally_passed") is True for row in group)
        results.append({
            "key": key,
            "label": label,
            "count": len(group),
            "passed": passed,
            "pass_rate": passed / len(group) if group else None,
            "mean_ms": round(mean(times), 2) if times else None,
            "timed": len(times),
        })
    return results
