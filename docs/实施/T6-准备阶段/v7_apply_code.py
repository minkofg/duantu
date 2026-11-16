from __future__ import annotations

from pathlib import Path


CODE_ROOT = Path(r"D:\ai\deepseek\毕业设计")
REALDATA = CODE_ROOT / "experiments" / "realdata.py"
STAGE_ROOT = Path(r"D:\ai\gpt-code\毕业设计\docs\实施\T6-准备阶段")
STAGED_FILES = {
    STAGE_ROOT / "staged_tests_realdata_v7.py": CODE_ROOT / "experiments" / "tests_realdata_v7.py",
    STAGE_ROOT / "staged_planning_test_realdata_business_v7.py": CODE_ROOT / "planning" / "test_realdata_business_v7.py",
}


NEW_WEEKDAY_RESOLVER = '''def _resolve_weekday_window(window: dict, *, applicable: date, on_date: str, base: dict) -> dict | None:
    """Resolve a sourced weekly schedule or a date-bound weekday schedule.

    Legacy rules without a scope still require explicit ISO date bounds. A recurring
    scope is accepted only when the source is explicitly marked weekly_regular or
    daily_regular and the rule has no finite date bounds.
    """

    rules = window.get("weekday_windows")
    if rules is None:
        return None

    scope = str(window.get("schedule_scope") or "")
    recurring_scopes = {"weekly_regular", "daily_regular"}
    if scope and scope not in recurring_scopes:
        return {
            **base,
            "status": "pending_source",
            "windows": [],
            "season": "",
            "boundary_source": "unsupported_schedule_scope",
            "last_sale_sod": None,
            "last_sale_display": "",
            "last_sale_status": "pending_source",
            "last_entry_sod": None,
            "last_entry_display": str(window.get("last_entry_display") or ""),
            "last_entry_status": "pending_source",
            "note": f"未知时窗范围标记 {scope!r}；时窗与截止保持待确认",
        }

    boundary_source = {
        "weekly_regular": "structured_weekly_regular",
        "daily_regular": "structured_daily_regular",
    }.get(scope, "structured_weekday_date_range")

    def pending(note: str) -> dict:
        return {
            **base,
            "status": "pending_source",
            "windows": [],
            "season": "",
            "boundary_source": boundary_source,
            "last_sale_sod": None,
            "last_sale_display": "",
            "last_sale_status": "pending_source",
            "last_entry_sod": None,
            "last_entry_display": str(window.get("last_entry_display") or ""),
            "last_entry_status": "pending_source",
            "note": note,
        }

    if not isinstance(rules, list) or not rules:
        return pending("weekday schedule metadata is empty or invalid; no time window was guessed")

    matching: list[dict] = []
    in_date_range = False
    for rule in rules:
        if not isinstance(rule, dict):
            return pending("weekday schedule rule is not an object")
        if scope in recurring_scopes:
            if rule.get("start_date") is not None or rule.get("end_date") is not None:
                return pending("recurring weekly scope cannot carry a finite date range")
            in_date_range = True
        else:
            try:
                start_date = date.fromisoformat(str(rule.get("start_date") or ""))
                end_date = date.fromisoformat(str(rule.get("end_date") or ""))
            except ValueError:
                return pending("weekday schedule requires explicit ISO start_date/end_date, including year")
            if start_date > end_date:
                return pending("weekday schedule date range is reversed")
            if not start_date <= applicable <= end_date:
                continue
            in_date_range = True

        weekdays = rule.get("weekdays")
        if not isinstance(weekdays, list) or any(
            isinstance(day, bool) or not isinstance(day, int) or not 1 <= day <= 7
            for day in weekdays
        ):
            return pending("weekday schedule requires ISO weekday numbers 1..7")
        if scope == "daily_regular" and set(weekdays) != set(range(1, 8)):
            return pending("daily_regular requires an explicit rule for all ISO weekdays 1..7")
        if applicable.isoweekday() in weekdays:
            matching.append(rule)

    if len(matching) != 1:
        if not in_date_range:
            note = f"{on_date} is outside the sourced weekday schedule; annual opening hours remain unknown"
        elif scope in recurring_scopes and not matching:
            note = f"{on_date} is not an opening weekday in the sourced recurring schedule; closure rules decide the date"
        else:
            note = f"{on_date} did not select exactly one weekday schedule; window and cutoff remain pending"
        return pending(note)

    rule = matching[0]
    start = rule.get("open_start_sod")
    end = rule.get("open_end_sod")
    entry = rule.get("last_entry_sod")
    sale = rule.get("last_sale_sod")
    for value in (start, end, entry, sale):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 86400):
            return pending("weekday schedule contains an invalid second-of-day value")
    if start is None or end is None or start >= end:
        return pending("weekday schedule open interval is missing or invalid")
    if entry is not None and not start <= entry <= end:
        return pending("weekday schedule last-entry cutoff is outside its open interval")
    if sale is not None and not start <= sale <= end:
        return pending("weekday schedule last-sale cutoff is outside its open interval")
    entry_display = str(rule.get("last_entry_display") or "")
    sale_display = str(rule.get("last_sale_display") or "")
    label = str(rule.get("label") or rule.get("rule_label") or "")
    return {
        **base,
        "status": "known",
        "windows": [{"open_start_sod": start, "open_end_sod": end, "label": label}],
        "season": str(rule.get("season") or ""),
        "boundary_source": boundary_source,
        "last_sale_sod": sale,
        "last_sale_display": sale_display,
        "last_sale_status": "known" if sale is not None else "unknown",
        "last_entry_sod": entry,
        "last_entry_display": entry_display,
        "last_entry_status": "known" if entry is not None else ("pending_source" if entry_display else "unknown"),
        "note": f"按适用日期 {on_date} 与ISO星期 {applicable.isoweekday()} 命中唯一来源规则；范围={scope or 'date_bound'}",
    }
'''


def replace_once(text: str, old: str, new: str, label: str) -> str:
    if new in text:
        return text
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"expected one {label} anchor, found {count}")
    return text.replace(old, new, 1)


def main() -> None:
    text = REALDATA.read_text(encoding="utf-8")
    if "boundary_source = {\n        \"weekly_regular\": \"structured_weekly_regular\"" not in text:
        start = text.index("def _resolve_weekday_window(")
        end = text.index("\n\ndef resolve_window(", start)
        text = text[:start] + NEW_WEEKDAY_RESOLVER + text[end:]

    text = replace_once(
        text,
        '                    "road_anchor": node.get("road_anchor"),\n                    "conflicts": list(node.get("conflicts") or []),',
        '                    "road_anchor": node.get("road_anchor"),\n'
        '                    "self_drive_eligibility": dict(node.get("self_drive_eligibility") or {"status": "eligible"}),\n'
        '                    "conflicts": list(node.get("conflicts") or []),',
        "catalog provenance self-drive eligibility",
    )

    text = replace_once(
        text,
        '            "road_anchor": node.get("road_anchor"),\n        }\n        nodes_out.append(payload)',
        '            "road_anchor": node.get("road_anchor"),\n'
        '            "self_drive_eligibility": dict(node.get("self_drive_eligibility") or {"status": "eligible"}),\n'
        '        }\n        nodes_out.append(payload)',
        "compiled self-drive eligibility",
    )

    text = replace_once(
        text,
        '        if not node.get("road_anchor"):\n            reasons.append("缺道路落点")\n        ticket_status = node.get("ticket_price_status", "unknown")',
        '        if not node.get("road_anchor"):\n            reasons.append("缺道路落点")\n'
        '        drive_eligibility = node.get("self_drive_eligibility") or {}\n'
        '        if drive_eligibility.get("status") == "excluded":\n'
        '            reason = str(drive_eligibility.get("reason") or "该节点未纳入当前自驾范围")\n'
        '            reasons.append("自驾准入未被当前单模式覆盖")\n'
        '            node_blocks.append((code, {"code": "SELF_DRIVE_ACCESS_UNSUPPORTED", "node_id": code, "status": "blocked", "message": reason}))\n'
        '        ticket_status = node.get("ticket_price_status", "unknown")',
        "candidate self-drive eligibility block",
    )
    REALDATA.write_text(text, encoding="utf-8")
    print(f"updated {REALDATA}")
    for staged, target in STAGED_FILES.items():
        if not staged.is_file():
            raise FileNotFoundError(staged)
        target.write_text(staged.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"created {target}")


if __name__ == "__main__":
    main()
