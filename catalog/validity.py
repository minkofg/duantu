"""Reference horizon for real venue data without a finite sourced calendar."""
from datetime import date


def reference_deadline(checked):
    """Inclusive calendar anniversary, shared by calculation and maintenance UI."""
    if checked is None:
        return None
    try:
        return checked.replace(year=checked.year + 1)
    except ValueError:
        return checked.replace(year=checked.year + 1, day=28)


def _has_finite_calendar(raw, day):
    if not isinstance(raw, dict) or raw.get("schedule_scope") in {"weekly_regular", "daily_regular"}:
        return False
    for rule in raw.get("weekday_windows") or []:
        if not isinstance(rule, dict):
            continue
        try:
            start = date.fromisoformat(str(rule.get("start_date", "")))
            end = date.fromisoformat(str(rule.get("end_date", "")))
            if start <= day <= end:
                return True
        except ValueError:
            continue
    return False


def apply_reference_period(version, applicable_date, result):
    place = getattr(version, "place", None)
    if not place or place.is_synthetic or place.kind == "origin" or not applicable_date:
        return result
    raw = ((version.source_metadata or {}).get("provenance") or {}).get("window_resolution_input")
    day = applicable_date if isinstance(applicable_date, date) else date.fromisoformat(str(applicable_date))
    if _has_finite_calendar(raw, day):
        return result  # The existing resolver already enforces the sourced dates.
    checked = getattr(place.dataset, "checked_at", None)
    if checked:
        until = reference_deadline(checked)
        result = {**result, "reference_checked_at": checked.isoformat(), "reference_valid_until": until.isoformat()}
        if day <= until:
            return result
        explanation = f"已超出核验日 {checked} 后一年的参考期（截止 {until}），请管理员重新核验开放资料。"
        boundary = "verification_expired"
    else:
        explanation = "缺少资料核验日期，请管理员重新核验并维护数据集核验日期。"
        boundary = "verification_date_missing"
    return {**result, "status": "pending_source", "windows": [], "last_entry_sod": None,
            "last_entry_status": "pending_source", "last_sale_sod": None, "last_sale_status": "pending_source",
            "reference_window_status": result.get("status", ""),
            "reference_boundary_source": result.get("boundary_source", ""), "boundary_source": boundary,
            "note": ((result.get("note") or "") + " " + explanation).strip()}


def reference_needs_review(resolution):
    return bool(resolution and resolution.get("boundary_source") in {"verification_expired", "verification_date_missing"})
