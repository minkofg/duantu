"""资料完备性与日期规则的单一判定入口。

两个概念分开表达，避免把“未知”写成“确实不需要”：
- `requires_reservation` / `rest_allowed` 仍是布尔值，但**是否可信**由配套的
  `*_status` 决定；状态为 `unknown` 时不得据此下结论；
- 闭馆/停开用**日期规则**表示（每周闭馆的星期 + 具体日期 + 说明），因此
  “每天 9—17”这种窗口不会冒充“覆盖了博物馆的周一闭馆”。

只读模块：不做任何写入，也不改 T1 核算规则；判定结果由适配层转成阻断项。
"""

from __future__ import annotations

from datetime import date, datetime

WEEKDAY_LABELS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def parse_closure_rules(raw) -> dict:
    """把闭馆规则规整成 `{"weekday_closed": [1..7], "closed_dates": [YYYY-MM-DD], "note": str}`。

    非法结构直接抛 `ValueError`，由调用方（表单/导入命令）转成可读错误；不静默丢字段。
    """

    if raw in (None, "", {}):
        return {"weekday_closed": [], "closed_dates": [], "note": ""}
    if not isinstance(raw, dict):
        raise ValueError("闭馆规则必须是对象。")
    unknown = set(raw) - {"weekday_closed", "closed_dates", "note"}
    if unknown:
        raise ValueError("闭馆规则含不支持的字段：" + "、".join(sorted(str(item) for item in unknown)))
    weekdays: list[int] = []
    for item in raw.get("weekday_closed") or []:
        if isinstance(item, bool) or not isinstance(item, int) or not 1 <= item <= 7:
            raise ValueError("每周闭馆的星期必须是 1—7 的整数（1=周一）。")
        if item not in weekdays:
            weekdays.append(item)
    dates: list[str] = []
    for item in raw.get("closed_dates") or []:
        text = str(item).strip()
        try:
            datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            raise ValueError(f"闭馆日期必须是 YYYY-MM-DD：{text}") from None
        if text not in dates:
            dates.append(text)
    return {"weekday_closed": sorted(weekdays), "closed_dates": sorted(dates), "note": str(raw.get("note") or "")}


def closure_reason(*, closure_rules, place_name: str, trip_date) -> str:
    """该日期是否命中闭馆规则；命中返回可读原因，未命中返回空串。"""

    rules = parse_closure_rules(closure_rules)
    if not rules["weekday_closed"] and not rules["closed_dates"]:
        return ""
    if isinstance(trip_date, datetime):
        trip_date = trip_date.date()
    if not isinstance(trip_date, date):
        try:
            trip_date = datetime.strptime(str(trip_date), "%Y-%m-%d").date()
        except ValueError:
            return ""
    iso_weekday = trip_date.isoweekday()
    if iso_weekday in rules["weekday_closed"]:
        return f"{place_name} 在 {trip_date}（{WEEKDAY_LABELS[iso_weekday - 1]}）按已登记规则闭馆。"
    if trip_date.isoformat() in rules["closed_dates"]:
        return f"{place_name} 在 {trip_date} 按已登记的临时停开/闭馆日期不可游览。"
    return ""


def completeness_flags(version) -> list[str]:
    """列出该资料版本仍**未知**的项；用于页面与后台如实展示，而不是补默认值。

    `not_applicable` 是**明确的判定**（例如起点不需要预约），不算未知。
    """

    if version is None:
        return ["没有任何资料版本"]
    flags: list[str] = []
    if version.ticket_status == "unknown":
        flags.append("票价未知")
    if version.duration_status == "unknown":
        flags.append("完整游览时长未知")
    if version.window_status == "unknown":
        flags.append("开放窗口未知")
    if getattr(version, "requires_reservation_status", "unknown") == "unknown":
        flags.append("是否需要预约未知")
    if getattr(version, "rest_allowed_status", "unknown") == "unknown":
        flags.append("是否允许安排休息未知")
    if getattr(version, "duration_source_kind", "unknown") != "official_measured":
        flags.append("游览时长不是官方实测来源")
    rules = parse_closure_rules(getattr(version, "closure_rules", None))
    if not rules["weekday_closed"] and not rules["closed_dates"]:
        flags.append("未登记任何闭馆/停开日期规则")
    return flags
