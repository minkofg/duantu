"""模板过滤器：把整数秒、整数分渲染成可读文本。"""

from __future__ import annotations

from django import template

register = template.Library()

SEGMENT_LABELS = {
    "drive": "驾车",
    "wait": "等待",
    "visit": "游览",
    "rest": "休息",
    "fixed_activity": "仍在游览",
}


@register.filter
def hhmm(value):
    if value is None or value == "":
        return "—"
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return "—"
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}"


@register.filter
def cents(value):
    if value is None or value == "":
        return "未知"
    try:
        amount = int(value)
    except (TypeError, ValueError):
        return "未知"
    return f"{amount / 100:.2f} 元"


@register.filter
def seconds_text(value):
    if value is None or value == "":
        return "未知"
    try:
        total = int(value)
    except (TypeError, ValueError):
        return "未知"
    return f"{total // 60} 分 {total % 60} 秒"


@register.filter
def minutes(value):
    """整数秒 → 用户单位「分钟」（向下取整）；未知返回破折号，不写零。

    用户先看到分钟；精确秒数只在技术详情里出现。
    """

    if value is None or value == "":
        return "—"
    try:
        total = int(value)
    except (TypeError, ValueError):
        return "—"
    if total == 0:
        return "0 分钟"
    if total < 60:
        return "不到 1 分钟"
    return f"{total // 60} 分钟"


@register.filter
def name_of(mapping, code):
    """把节点/景点编码显示成名称；查不到就原样回显编码，不编造。"""

    if isinstance(mapping, dict):
        return mapping.get(code, code)
    return code


@register.filter
def segment_label(kind):
    return SEGMENT_LABELS.get(str(kind), str(kind))


@register.filter
def get_item(mapping, key):
    """字典取值：模板里按 ID 查名称用。"""

    if isinstance(mapping, dict):
        return mapping.get(key)
    return None


@register.filter
def dash(value):
    """只有**缺失**才显示破折号；合法的 0 必须原样显示。"""

    if value is None or value == "":
        return "—"
    return value


@register.filter
def hms(value):
    """HH:MM:SS，用于 step="1" 的时间控件，保留秒精度。

    既接受当日整数秒，也接受已经是 `HH:MM:SS` 的字符串（表单回填时直接透传）。
    """

    if value is None or value == "":
        return ""
    text = str(value)
    if ":" in text:
        return text
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return ""
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


@register.filter
def yuan(value):
    if value is None or value == "":
        return ""
    try:
        return f"{int(value) / 100:.2f}"
    except (TypeError, ValueError):
        return ""


@register.filter
def seg_seconds(segment):
    """核算快照里的段是字典，按起止求时长。"""

    try:
        return int(segment["end_sod"]) - int(segment["start_sod"])
    except (KeyError, TypeError, ValueError):
        return "—"


@register.filter
def yesno_cn(value):
    return "是" if value else "否"


#: 费用口径（`AiCall.cost_basis`）的中文说明；未知不猜
COST_BASIS_LABELS = {
    "reserved": "保守占用（用量未知）",
    "estimate": "用量估算",
    "unknown": "未知",
}


@register.filter
def cost_basis_cn(value):
    """费用口径中文说明；空值或未知码原样回显为「未知」，不编造。"""

    text = str(value or "")
    if not text:
        return "—"
    return COST_BASIS_LABELS.get(text, f"未知（{text}）")


@register.filter
def yuan_from_micros(value):
    """微元换算成元（1 元 = 1 000 000 微元）；未知返回空串，合法 0 返回 0.000000。"""

    if value is None or value == "":
        return ""
    try:
        micros = int(value)
    except (TypeError, ValueError):
        return ""
    return f"{micros / 1_000_000:.6f}"
