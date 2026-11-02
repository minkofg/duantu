"""解释可证明的规划冲突，不改变路线核算规则。"""

from catalog.rules import closure_reason
from catalog.validity import reference_needs_review

from .calc_adapter import _window_resolution_for_version


def planning_conflicts(*, places, days, required=(), bookings=None, budget_cents=None):
    """days 为 (日期, 出发秒数, 返程时限秒数) 序列。

    已声明预约将景点约束到指定日期；未预约的可选候选不阻断整体规划；
    日历事实未知时交由既有校验链路处理。
    """
    bookings = bookings or {}
    required = set(required)
    messages = []
    prices = []
    for place in places:
        version = getattr(place, "version", None) or place.latest_version()
        if version is None:
            continue
        if place.code in required and version.ticket_status == "known" and version.ticket_cents is not None:
            prices.append((place.name, version.ticket_cents))
        if place.code not in required and place.code not in bookings:
            continue
        eligible = [item for item in days if place.code not in bookings or str(item[0]) in bookings[place.code]]
        failures = []
        for day, depart, deadline in eligible:
            resolution = _window_resolution_for_version(version, day)
            if reference_needs_review(resolution):
                failures.append("")
                continue
            closed = closure_reason(closure_rules=version.closure_rules, place_name=place.name, trip_date=day)
            if closed:
                remedy = ("请更换预约日期或取消必去。" if place.code in required
                          else "请更换预约日期、取消该预约或移除该景点。")
                failures.append(closed + " 无法在该日安排游览，" + remedy)
                continue
            reason = ""
            if resolution.get("status") == "known" and depart is not None and deadline is not None:
                windows = []
                for window in resolution.get("windows", ()):
                    start, end = ((window["open_start_sod"], window["open_end_sod"])
                                  if isinstance(window, dict) else window)
                    windows.append((start, end))
                duration = version.visit_duration_seconds if version.duration_status == "known" else 0
                cutoff = resolution.get("last_entry_sod")
                entry_start, entry_end = version.entry_window_start_sod, version.entry_window_end_sod
                if windows and not any(
                    max(start, depart, entry_start or 0) + (duration or 0) <= min(end, deadline)
                    and max(start, depart, entry_start or 0) <= (cutoff if cutoff is not None else 86399)
                    and (entry_end is None or max(start, depart, entry_start or 0) < entry_end)
                    for start, end in windows
                ):
                    remedy = ("请调整每日时间、更换预约日期或取消必去。" if place.code in required
                              else "请调整每日时间、更换预约日期或取消该预约。")
                    reason = (f"{place.name}在 {day} 的开放/入园时段与当日出发、最晚返回时间"
                              "无法容纳完整游览，" + remedy)
            failures.append(reason)
        # 带日期的预约为显式约束，逐条报告不可行日期。
        # 未预约的必去场馆仅在全部行程日均不可行时阻断。
        if place.code in bookings or failures and all(failures):
            if place.code not in bookings and len(eligible) > 1:
                messages.append(f"必去景点{place.name}在全部行程日均无法安排：")
            messages.extend(reason for reason in failures if reason)
    if budget_cents is not None and sum(price for _, price in prices) > budget_cents:
        names = "、".join(name for name, _ in prices)
        total = sum(price for _, price in prices)
        messages.append(f"必去景点{names}的标准门票合计 {total / 100:.2f} 元，超过单人门票预算 "
                        f"{budget_cents / 100:.2f} 元，请提高预算或取消部分必去景点。")
    return tuple(dict.fromkeys(messages))
