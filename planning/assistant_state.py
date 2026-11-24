"""Keep candidate constraints and dated reservations consistent across draft modes."""

import re

from .dates import planning_date
from .errors import InvalidInput


_DAY = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
_CLOCK = r"(?:[01]?\d|2[0-3])[:：][0-5]\d(?::[0-5]\d)?"
_TIME = re.compile(rf"(?<!\d){_CLOCK}(?:\s*[-–—~～至]\s*{_CLOCK})?(?!\d)")
_SEPARATORS = " \t|:：,，、/;；@—–"


def reservation_row(line):
    """Read a date, venue identifier or name, and optional clock times."""
    if not isinstance(line, str) or len(matches := list(_DAY.finditer(line))) != 1:
        raise InvalidInput("请填写预约日期和本次候选景点。")
    day = planning_date(matches[0][0]).isoformat()
    remainder = re.sub(r"^T(?=\d)", "", line[matches[0].end():])
    remainder = line[:matches[0].start()] + " " + remainder
    venue, times = _TIME.subn(" ", remainder)
    venue = venue.strip(_SEPARATORS)
    if not venue:
        raise InvalidInput("请填写预约日期和本次候选景点。")
    return day, venue, bool(times)


def candidate_codes(values):
    return list(dict.fromkeys([*values.get("candidate_codes", []), *values.get("recommended_codes", [])]))


def reservation_bounds(values, dates):
    if dates:
        return dates.get("departure_date"), dates.get("return_date")
    day = values.get("trip_date")
    return day, day


def dated_reservations(values, dates):
    if not dates:
        day = values.get("trip_date")
        return {code: [day] for code in values.get("reservation_codes", []) if day}
    bookings = {}
    for line in dates.get("reservation_lines", []):
        try:
            day, code, _ = reservation_row(line)
        except InvalidInput:
            continue
        if day not in bookings.setdefault(code, []):
            bookings[code].append(day)
    return bookings


def merge_constraints(before, state, catalog, arguments):
    """Apply a validated candidate patch and reconcile all of its dependent facts."""
    values, old_values = state["values"], before["values"]
    dates, old_dates = state.get("multiday"), before.get("multiday") or {}
    names = {place.code: place.name for place in catalog.get("attractions", [])}
    candidates = set(candidate_codes(values))
    visitable = candidates - {dates.get("lodging_code")} if dates else candidates
    released = {}
    for field, label, allowed in (
        ("must_visit_codes", "必去", candidates),
        ("rest_node_codes", "固定休息地点", candidates | {values.get("origin_code")}),
        ("seed_order", "", candidates),
    ):
        if label:
            for code in old_values.get(field, []):
                if code not in allowed:
                    released.setdefault(code, []).append(label)
        if field in values:
            values[field] = [code for code in values[field] if code in allowed]

    bookings = dated_reservations(old_values, old_dates)
    pending = list(old_dates.get("undated_reservation_codes", []))
    start, end = reservation_bounds(values, dates)
    range_changed = reservation_bounds(old_values, old_dates) != (start, end)
    cancelled = set(arguments.get("_cancel_reservation_codes", []))
    dated_patch, single_patch = arguments.get("reservation_lines"), arguments.get("reservation_codes")
    undated_patch = arguments.get("undated_reservation_codes", [])
    if not (cancelled or dated_patch or single_patch or undated_patch) and [] in (dated_patch, single_patch):
        # An explicit empty list remains the provider contract for cancelling all.
        cancelled.update(bookings.keys() | set(pending))
    known_booked = bookings.keys() | set(pending)
    removed = set(candidate_codes(old_values)) - visitable
    for code in sorted(known_booked - visitable):
        released.setdefault(code, []).append("预约")
    out_of_range = []
    stale_rows = set()
    for code, days in list(bookings.items()):
        if code in cancelled or code not in visitable:
            del bookings[code]
            continue
        outside = [day for day in days if (start and day < start) or (end and day > end)]
        if outside:
            out_of_range.append(f"{names.get(code, code)}（{'、'.join(outside)}）")
            stale_rows.update((day, code) for day in outside)
        bookings[code] = [day for day in days if day not in outside]

    incoming, has_time = {}, False
    for line in dated_patch or ():
        day, code, timed = reservation_row(line)
        if code in removed or code in cancelled or (range_changed and (day, code) in stale_rows):
            continue
        if code not in visitable:
            raise InvalidInput("请确认预约的是本次行程里的哪处景点。")
        if not dates and day != start:
            raise InvalidInput("请核对预约日期，单日预约须与当前出游日期一致。")
        if not start or day < start or end and day > end:
            raise InvalidInput("请核对预约日期，填写行程日期范围内的具体日期。")
        if day not in incoming.setdefault(code, []):
            incoming[code].append(day)
        has_time |= timed
    for code in single_patch or ():
        if code in removed or code in cancelled:
            continue
        if code not in visitable:
            raise InvalidInput("请确认预约的是本次行程里的哪处景点。")
        if not start:
            raise InvalidInput("先告诉我出游日期，再确认预约。")
        if dates:
            pending.append(code)
        else:
            incoming.setdefault(code, [start])
    bookings.update(incoming)
    pending.extend(undated_patch)
    pending = [code for code in dict.fromkeys(pending)
               if code in visitable and code not in cancelled and not bookings.get(code)]

    if dates:
        values["reservation_codes"] = []
        dates["reservation_lines"] = [f"{day} {code}" for code, days in bookings.items() for day in days]
        if pending:
            dates["undated_reservation_codes"] = pending
        else:
            dates.pop("undated_reservation_codes", None)
    else:
        values["reservation_codes"] = [code for code, days in bookings.items() if start in days]

    notes = [f"已同步解除{names.get(code, code)}的" + "、".join(labels) + "。"
             for code, labels in released.items()]
    if out_of_range:
        notes.append("已清除超出行程日期范围的预约：" + "、".join(out_of_range) + "。")
    cancelled_confirmations = cancelled & known_booked & visitable
    if cancelled_confirmations:
        notes.append("已取消预约确认：" + "、".join(names.get(code, code) for code in sorted(cancelled_confirmations)) + "。")
    if has_time:
        notes.append("已按日期记录预约，具体时段未参与核算。")
    return notes
