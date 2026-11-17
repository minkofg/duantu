"""轻量化管理门户（/manage/）的日常运营概览汇总与预算调整服务。"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Count, F, Q

from catalog.models import Place, PlaceKind
from maps import config as amap_config
from planning import ai_services, management_metrics, stats_services
from planning.models import (
    AiBudget,
    AiLedger,
    AiLedgerStatus,
    GenerationRequest,
    MICROS_PER_CENT,
)
from sharing.models import CommentStatus, PublicRoute, PublicRouteComment, PublicStatus

#: 演示预算上限的默认值（¥10.00）与允许输入的最大值（¥10,000.00）
DEFAULT_DEMO_BUDGET_MICROS = 1000 * MICROS_PER_CENT
MAX_DEMO_BUDGET_YUAN = Decimal("10000.00")
MICROS_PER_YUAN = Decimal("1000000")
TWO_DECIMALS = Decimal("0.01")


def format_yuan_from_micros(micros: int | None) -> str:
    """将微元金额四舍五入为人民币元（两位小数字符串，不含货币符号）。"""

    if micros is None:
        return "0.00"
    amount = (Decimal(int(micros)) / MICROS_PER_YUAN).quantize(TWO_DECIMALS, rounding=ROUND_HALF_UP)
    return f"{amount:.2f}"


def _amap_summary() -> dict:
    raw = amap_config.load_config().public_status()
    online = bool(raw.get("sdk_ready"))
    if online and raw.get("service_host_ready"):
        detail = "网页地图与同源代理配置就绪"
    elif online:
        detail = "网页地图脚本已就绪（未配置安全密钥）"
    elif not raw.get("map_enabled"):
        detail = "地图开关未启用，当前走离线降级展示"
    else:
        detail = "缺少必需的地图配置，当前走离线降级展示"
    return {
        "online": online,
        "state_label": "在线" if online else "离线",
        "detail": detail,
        "service_host_ready": bool(raw.get("service_host_ready")),
    }


def _budget_summary() -> dict:
    budget = AiBudget.current()
    committed_micros = int(budget.spent_micros) + int(budget.reserved_micros)
    remaining_micros = max(0, int(budget.budget_micros) - committed_micros)
    if budget.budget_micros > 0:
        used_percent = min(100, round(committed_micros * 100 / budget.budget_micros))
    else:
        used_percent = 100
    settled_calls = AiLedger.objects.filter(status=AiLedgerStatus.SETTLED).count()
    unknown_calls = (
        AiLedger.objects.filter(status=AiLedgerStatus.SETTLED)
        .exclude(cost_basis="estimate")
        .count()
    )
    return {
        "budget_micros": int(budget.budget_micros),
        "spent_micros": int(budget.spent_micros),
        "reserved_micros": int(budget.reserved_micros),
        "remaining_micros": remaining_micros,
        "budget_yuan": format_yuan_from_micros(budget.budget_micros),
        "spent_yuan": format_yuan_from_micros(budget.spent_micros),
        "reserved_yuan": format_yuan_from_micros(budget.reserved_micros),
        "remaining_yuan": format_yuan_from_micros(remaining_micros),
        "default_budget_yuan": format_yuan_from_micros(DEFAULT_DEMO_BUDGET_MICROS),
        "used_percent": used_percent,
        "exhausted": remaining_micros <= 0,
        "settled_calls": settled_calls,
        "unknown_calls": unknown_calls,
    }


def _ai_summary() -> dict:
    status = ai_services.ai_status()
    return {
        "live_available": bool(status.get("live_available")),
        "state_label": "已就绪" if status.get("live_available") else "暂不可用",
        "model_id": status.get("model_id") or "未配置",
        "blockers": list(status.get("blockers") or ()),
        "effective_price_version": (status.get("budget") or {}).get("effective_price_version") or "未配置",
    }


def _planning_cards() -> tuple[dict, dict]:
    requests_qs = GenerationRequest.objects.select_related("search_run", "ai_batch").prefetch_related("ai_batch__calls")
    single = stats_services.summarise(requests_qs)
    pass_rate = single["pass_rate"]
    single_card = {
        "total": single["total"],
        "formal_terminal": single["formal_terminal"],
        "passed": single["passed"],
        "pass_rate": pass_rate,
        "pass_rate_display": f"{pass_rate:.1%}" if pass_rate is not None else "不适用",
    }
    multiday = management_metrics.multiday_summary()
    md_rate = multiday["pass_rate"]
    multiday_card = {
        "total": multiday["total"],
        "passed": multiday["passed"],
        "pass_rate_display": f"{md_rate:.1%}" if md_rate is not None else "不适用",
    }
    return single_card, multiday_card


def build_overview_context() -> dict:
    """汇总 /manage/ 首页展示所需的系统状态、AI 额度、4 张业务卡与常用入口。"""

    amap = _amap_summary()
    ai = _ai_summary()
    budget = _budget_summary()

    place_counts = Place.objects.filter(is_synthetic=False).aggregate(
        attractions_total=Count("pk", filter=Q(kind=PlaceKind.ATTRACTION)),
        attractions_enabled=Count("pk", filter=Q(kind=PlaceKind.ATTRACTION, is_enabled=True)),
        origins_total=Count("pk", filter=Q(kind=PlaceKind.ORIGIN)),
        origins_enabled=Count("pk", filter=Q(kind=PlaceKind.ORIGIN, is_enabled=True)),
    )
    route_counts = PublicRoute.objects.aggregate(
        routes_total=Count("pk"),
        routes_published=Count("pk", filter=Q(status=PublicStatus.PUBLISHED)),
    )
    comment_counts = PublicRouteComment.objects.aggregate(
        comments_total=Count("pk"),
        comments_visible=Count("pk", filter=Q(status=CommentStatus.VISIBLE)),
    )
    planning_card, multiday_card = _planning_cards()

    return {
        "status": {
            "amap": amap,
            "ai": ai,
            "budget": budget,
        },
        "cards": {
            "places": place_counts,
            "sharing": {**route_counts, **comment_counts},
            "planning": planning_card,
            "multiday": multiday_card,
            "ai_spend": {
                "spent_yuan": budget["spent_yuan"],
                "settled_calls": budget["settled_calls"],
                "reserved_yuan": budget["reserved_yuan"],
                "has_reserved": budget["reserved_micros"] > 0,
            },
        },
    }


def _parse_budget_yuan_to_micros(raw_yuan: str) -> tuple[int | None, str]:
    text = str(raw_yuan or "").strip()
    if not text:
        return None, "请输入演示预算上限（元）。"
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None, "请输入有效的数字金额（例如 15.00）。"
    if not amount.is_finite():
        return None, "请输入有效的有限数字金额。"
    if amount <= 0:
        return None, "演示预算上限必须大于 0 元。"
    exponent = amount.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -2:
        return None, "金额最多支持两位小数（精确到分）。"
    if amount > MAX_DEMO_BUDGET_YUAN:
        return None, f"演示预算上限不能超过 ¥{MAX_DEMO_BUDGET_YUAN:.2f}。"
    return int((amount * MICROS_PER_YUAN).to_integral_value()), ""


def update_demo_budget(*, action: str, raw_yuan: str = "") -> tuple[bool, str]:
    """校验并原子更新演示预算上限（仅调整 budget_micros，不抹除已消费账目）。"""

    if action == "reset":
        new_micros = DEFAULT_DEMO_BUDGET_MICROS
    elif action == "update":
        new_micros, error = _parse_budget_yuan_to_micros(raw_yuan)
        if new_micros is None:
            return False, error
    else:
        return False, "不支持的预算操作类型。"

    with transaction.atomic():
        budget = AiBudget.current()
        updated = AiBudget.objects.filter(
            pk=budget.pk,
            reserved_micros__lte=new_micros - F("spent_micros"),
        ).update(budget_micros=new_micros)

    if not updated:
        latest = AiBudget.current()
        committed = int(latest.spent_micros) + int(latest.reserved_micros)
        committed_yuan = format_yuan_from_micros(committed)
        if action == "reset":
            return False, f"当前已消耗与预留合计为 ¥{committed_yuan}，已超过默认上限 ¥{format_yuan_from_micros(DEFAULT_DEMO_BUDGET_MICROS)}，请直接输入更高的预算上限。"
        return False, f"新预算上限不能低于当前已消耗与已预留合计（¥{committed_yuan}）。"

    formatted = format_yuan_from_micros(new_micros)
    if action == "reset":
        return True, f"已恢复演示预算默认上限 ¥{formatted}。"
    return True, f"已将演示预算上限更新为 ¥{formatted}。"
