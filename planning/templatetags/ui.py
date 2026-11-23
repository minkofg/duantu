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


CORRECTION_TARGET_LABELS = {
    "visit": "游览记录",
    "payment": "已付门票",
    "rest": "休息记录",
}

CORRECTION_FIELD_LABELS = {
    "arrive_sod": "到达时间",
    "visit_start_sod": "开始游览时间",
    "leave_sod": "离开时间",
    "result": "游览结果",
    "amount_cents": "已付金额",
    "amount_known": "金额是否已知",
    "start_sod": "休息开始时间",
    "end_sod": "休息结束时间",
    "kind": "休息结果",
}

VISIT_RESULT_LABELS = {
    "completed": "已完成游览",
    "left_early": "中途离开",
}

REST_KIND_LABELS = {
    "done": "已完成休息",
    "missed": "已错过休息",
}


@register.filter
def yuan_display_from_micros(value):
    """面向普通用户的微元转人民币元（保留 4 位小数以便查看小额开销）。"""

    if value is None or value == "":
        return "暂无"
    try:
        micros = int(value)
    except (TypeError, ValueError):
        return "暂无"
    if micros == 0:
        return "0.00 元"
    yuan_val = micros / 1_000_000
    if yuan_val < 0.01:
        return f"约 {yuan_val:.4f} 元"
    return f"约 {yuan_val:.2f} 元"


@register.filter
def correction_target_label(value):
    return CORRECTION_TARGET_LABELS.get(str(value), str(value))


@register.filter
def correction_field_label(value):
    return CORRECTION_FIELD_LABELS.get(str(value), str(value))


@register.filter
def correction_value_display(value, field):
    if value is None or value == "":
        return "未确认" if field in {"result", "amount_cents"} else "—"
    text = str(value)
    if field in {"arrive_sod", "visit_start_sod", "leave_sod", "start_sod", "end_sod"}:
        return hhmm(text)
    if field == "amount_cents":
        return cents(text)
    if field == "amount_known":
        return "已知" if text.lower() in {"true", "1", "yes"} else "未知"
    if field == "result":
        return VISIT_RESULT_LABELS.get(text, text)
    if field == "kind":
        return REST_KIND_LABELS.get(text, text)
    return text


@register.filter
def friendly_condition_label(label):
    text = str(label or "")
    return {
        "出发时刻（当日秒）": "出发时间",
        "返程截止（当日秒）": "返程截止",
        "单人门票预算（分）": "单人门票预算",
        "标准票价（分）": "标准票价",
        "游玩时长（秒）": "参考游玩时长",
        "完整游览（秒）": "参考游玩时长",
        "开放窗口（当日秒）": "开放时间",
        "最晚入园（秒）": "最晚入园",
        "路段耗时（秒）": "驾车耗时",
    }.get(text, text)


def _format_interval_list(text: str) -> str:
    parts = []
    for item in text.split("；"):
        item = item.strip()
        if "-" in item:
            a, b = item.split("-", 1)
            parts.append(f"{hhmm(a)}–{hhmm(b)}")
        else:
            parts.append(item)
    return "；".join(parts)


@register.filter
def friendly_condition_value(value, label_and_names=None):
    """将条件对照或资料差异中的工程单位转成大白话展示（纯显示）。"""

    if value is None or value == "":
        return "—"
    text = str(value)
    if text in {"（尚无确认条件）", "无", "—", "自动选择资料明确允许地点"}:
        return text
    if isinstance(label_and_names, tuple) and len(label_and_names) == 2:
        label, names = label_and_names
    else:
        label, names = str(label_and_names or ""), None
    if label in {"固定休息", "开放窗口（当日秒）"} and "-" in text:
        return _format_interval_list(text)
    if label == "最晚入园（秒）" or "（当日秒）" in label:
        return hhmm(text)
    if "（分）" in label:
        return cents(text)
    if "（秒）" in label:
        return minutes(text)
    if label in {"要求预约", "允许安排休息"}:
        return {"True": "是", "False": "否", "true": "是", "false": "否"}.get(text, text)
    if label in {"票价状态", "时长状态", "开放窗口状态"}:
        return {"known": "已核实", "unknown": "待核实", "not_applicable": "不适用"}.get(text, text)
    if names and label in {"候选景点", "必去景点", "固定休息地点", "预约景点"}:
        return "、".join(names.get(code.strip(), code.strip()) for code in text.split("、") if code.strip())
    return text


@register.filter
def friendly_target(target, names=None):
    """将资料差异里的 `from_code → to_code` 路段编码转为名称展示。"""

    text = str(target or "")
    if isinstance(names, dict) and " → " in text:
        left, right = text.split(" → ", 1)
        return f"{names.get(left.strip(), left.strip())} → {names.get(right.strip(), right.strip())}"
    return text


@register.filter
def pair_with(label, names):
    return (str(label or ""), names if isinstance(names, dict) else {})
