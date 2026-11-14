"""纯草稿状态机，独立于 Session、模型与工具协议。"""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass, fields, replace
from datetime import date, time
from decimal import Decimal, InvalidOperation
import re


_DATE_FIELDS = ("departure_date", "return_date")
OPTIONAL_CONFIRMATION_FIELDS = ("interest_tags", "reservation_preference", "excluded_codes")
_CLOCK_FIELDS = ("depart", "deadline", "daily_depart", "daily_deadline")
_PLACE_FIELDS = ("candidate_codes", "recommended_codes", "must_visit_codes", "excluded_codes", "seed_order")
_CROSS_DAY_FIELDS = ("return_date", "lodging_code", "daily_depart", "daily_deadline")
_SCALAR_FIELDS = (*_DATE_FIELDS, *_CLOCK_FIELDS, "origin_code", "lodging_code",
                  "budget_yuan", "reservation_preference")
_OPTIONAL_FIELDS = ("interest_tags",)
_QUESTION_SLOTS = {"trip_mode", *_SCALAR_FIELDS, *_PLACE_FIELDS, *_OPTIONAL_FIELDS, "reservations"}
_SLOT_ALIASES = {"trip_date": "departure_date", "reservation_codes": "reservations",
                 "reservation_lines": "reservations", "undated_reservation_codes": "reservations"}
_RESERVATION_SEPARATOR = re.compile(r"[\s|:：,，、/]+")
_CLOCK = re.compile(r"[0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?")
_REQUIRED_FIELDS = ("departure_date", "origin_code", "depart", "deadline", "budget_yuan", "candidate_codes")
_MAX_DAYS = 14  # 与 multiday.MAX_DAYS 保持一致。
_DAILY_DEFAULTS = ("09:00:00", "18:00:00")  # 跨日表单默认值。
_UNSET = object()


@dataclass(frozen=True)
class Reservation:
    code: str
    day: str | None = None  # None 表示已陈述预约但日期尚待确认。


@dataclass(frozen=True)
class PendingQuestion:
    slot: str
    place_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class DraftChange:
    field: str
    before: object
    after: object


@dataclass(frozen=True)
class DraftIssue:
    field: str
    reason: str
    code: str = ""
    day: str | None = None

    @property
    def message(self):
        fallback = f"{self.field}：{self.reason}"
        if self.field == "reservations" and self.code:
            subject = f"{self.code}（{self.day or '日期待确认'}）"
            return {
                "excluded_place": f"{subject}已排除，无法保留预约。",
                "not_a_candidate": f"{subject}不在候选清单，无法保留预约。",
                "outside_trip_dates": f"{subject}的预约日期超出当前行程范围。",
                "cancelled": f"{subject}的预约已取消。",
                "date_confirmed": f"{self.code}的预约日期已确认。",
                "reservation_required": f"{self.code}需要确认预约。",
                "reservation_date_required": f"{self.code}需要确认预约日期。",
                "requirement_unknown": f"{self.code}的预约要求待核实。",
            }.get(self.reason, fallback)
        return fallback


@dataclass(frozen=True)
class DraftState:
    trip_mode: str = "single"
    departure_date: str = ""
    return_date: str = ""
    depart: str = ""
    deadline: str = ""
    daily_depart: str = ""
    daily_deadline: str = ""
    origin_code: str = ""
    lodging_code: str = ""
    budget_yuan: str = ""
    reservation_preference: str = ""
    interest_tags: tuple[str, ...] = ()
    candidate_codes: tuple[str, ...] = ()
    recommended_codes: tuple[str, ...] = ()
    must_visit_codes: tuple[str, ...] = ()
    excluded_codes: tuple[str, ...] = ()
    seed_order: tuple[str, ...] = ()
    rest_intervals: tuple[tuple[int, int, str], ...] = ()
    rest_node_codes: tuple[str, ...] = ()
    reservations: tuple[Reservation, ...] = ()
    pending_question: PendingQuestion | None = None
    uncertain_fields: tuple[str, ...] = ()
    version: int = 0

    @classmethod
    def from_session_dict(cls, session):
        """读取规范草稿表示，或将旧版 values/multiday 包装迁移为规范结构。"""
        session = _mapping(session)
        values = _mapping(session.get("values")) if "values" in session else session
        multiday = _mapping(session.get("multiday"))
        raw = {**values, **multiday}
        mode = "multiday" if multiday or raw.get("trip_mode") == "multiday" else "single"
        raw.setdefault("departure_date", values.get("trip_date"))
        scalars = {key: _scalar(key, raw.get(key)) or "" for key in _SCALAR_FIELDS}
        if mode == "single":
            scalars.update(dict.fromkeys(_CROSS_DAY_FIELDS, ""))
        places = {key: _strings(raw.get(key)) for key in _PLACE_FIELDS}
        excluded = places["excluded_codes"]
        for key in _PLACE_FIELDS:
            if key != "excluded_codes":
                places[key] = _without(places[key], excluded)
        # 旧版生成器将推荐景点一并纳入候选集合。
        if "values" in session:
            places["candidate_codes"] = _union(places["candidate_codes"], places["recommended_codes"])
        places["candidate_codes"] = _union(places["candidate_codes"], places["must_visit_codes"])
        places["seed_order"] = tuple(code for code in places["seed_order"] if code in places["candidate_codes"])
        uncertain = _slots(session.get("uncertain_fields"))
        question = _question(session.get("pending_question"))
        if "pending_question" not in session and uncertain:
            question = PendingQuestion(uncertain[0])
        version = session.get("version")
        draft = cls(
            trip_mode=mode, **scalars, **places, interest_tags=_strings(raw.get("interest_tags")),
            rest_intervals=_rest_intervals(raw.get("rest_intervals")),
            rest_node_codes=_strings(raw.get("rest_node_codes")), uncertain_fields=uncertain,
            pending_question=question, version=version if type(version) is int and version >= 0 else 0,
        )
        if "reservations" in raw:
            bookings = (_reservation(item) for item in _sequence(raw["reservations"]))
        elif mode == "multiday":
            bookings = (
                *(_reservation(item) for item in _sequence(raw.get("reservation_lines"))),
                *(Reservation(code) for code in _strings(raw.get("undated_reservation_codes"))),
            )
        else:
            bookings = (Reservation(code, draft.departure_date or None)
                        for code in _strings(raw.get("reservation_codes")))
        draft = replace(draft, reservations=_valid_reservations(draft, bookings))
        validate_invariants(draft)
        return draft

    def to_session_dict(self):
        """返回可直接 JSON 序列化的草稿字段字典。"""
        validate_invariants(self)
        # asdict 返回独立副本，并将元组转为列表以便 Session 序列化。
        result = asdict(self)
        for key in (*_PLACE_FIELDS, *_OPTIONAL_FIELDS, "rest_node_codes", "uncertain_fields"):
            result[key] = list(result[key])
        result["rest_intervals"] = [list(item) for item in self.rest_intervals]
        result["reservations"] = list(result["reservations"])
        if self.pending_question:
            result["pending_question"]["place_codes"] = list(self.pending_question.place_codes)
        return result


@dataclass(frozen=True)
class DraftTransition:
    state: DraftState
    changes: tuple[DraftChange, ...]
    pending_confirmations: tuple[PendingQuestion, ...]
    rejected: tuple[DraftIssue, ...]
    removals: tuple[DraftIssue, ...]
    query_facts: tuple[object, ...]


@dataclass(frozen=True)
class DraftReadiness:
    missing_fields: tuple[str, ...]
    issues: tuple[DraftIssue, ...]
    pending_confirmations: tuple[PendingQuestion, ...]
    unverified_reservation_codes: tuple[str, ...]
    effective_daily_depart: str = ""
    effective_daily_deadline: str = ""
    conflict_messages: tuple[str, ...] = ()

    @property
    def ready(self):
        return not (self.missing_fields or self.issues or self.conflict_messages)


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _sequence(value):
    return value if isinstance(value, (list, tuple)) else ()


def _strings(value):
    return tuple(dict.fromkeys(item.strip() for item in _sequence(value)
                               if isinstance(item, str) and item.strip()))


def _union(*groups):
    return tuple(dict.fromkeys(item for group in groups for item in group))


def _without(values, removed):
    removed = set(removed)
    return tuple(value for value in values if value not in removed)


def _iso_date(raw):
    if not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _planning_day(raw):
    parsed = _iso_date(raw)
    # 与 dates.py 中的规划日历范围保持一致。
    return parsed.isoformat() if parsed and 2000 <= parsed.year <= 2100 else None


def _scalar(key, value):
    """返回规范化文本；清空返回空串，无效输入返回 None。"""
    if value is None or isinstance(value, str) and not value.strip():
        return ""
    if key == "budget_yuan":
        if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
            return None
        try:
            amount = Decimal(str(value))
        except InvalidOperation:
            return None
        if amount.is_finite() and 0 <= amount < 100_000_000 and amount.as_tuple().exponent >= -2:
            return format(amount, "f")
        return None
    if not isinstance(value, str):
        return None
    value = value.strip()
    if key in _DATE_FIELDS:
        return _planning_day(value)
    if key in _CLOCK_FIELDS:
        if not _CLOCK.fullmatch(value):
            return None
        try:
            return time.fromisoformat(value.zfill(8 if value.count(":") == 2 else 5)).isoformat()
        except ValueError:
            return None
    if key == "reservation_preference" and value not in ("any", "not_required"):
        return None
    return value


def _rest_intervals(value):
    return tuple(tuple(item) for item in _sequence(value) if isinstance(item, (list, tuple))
                 and len(item) == 3 and type(item[0]) is int and type(item[1]) is int
                 and isinstance(item[2], str))


def _slot(value):
    return _SLOT_ALIASES.get(value, value)


def _slots(value):
    return _union((_slot(item) for item in _strings(value) if _slot(item) in _QUESTION_SLOTS))


def _question(value):
    if isinstance(value, PendingQuestion):
        value = asdict(value)
    value = _mapping(value)
    slot = value.get("slot")
    if isinstance(slot, str) and _slot(slot) in _QUESTION_SLOTS:
        return PendingQuestion(_slot(slot), _strings(value.get("place_codes")))
    return None


def normalize_reservation_lines(lines):
    """规范化带日期的预约记录行，供助手调用方使用。"""
    normalized = []
    for line in lines or ():
        if not isinstance(line, str):
            continue
        parts = [item for item in _RESERVATION_SEPARATOR.split(line.strip()) if item]
        if len(parts) != 2:
            continue
        for index, token in enumerate(parts):
            if day := _iso_date(token):
                normalized.append(f"{day.isoformat()} {parts[1 - index]}")
                break
    return list(dict.fromkeys(normalized))


def _reservation(raw):
    if isinstance(raw, str):
        lines = normalize_reservation_lines((raw,))
        if len(lines) != 1:
            return None
        day, code = lines[0].split()
        if _iso_date(code):
            return None
    elif isinstance(raw, Reservation):
        code, day = raw.code, raw.day
    else:
        raw = _mapping(raw)
        code, day = raw.get("code"), raw.get("day")
    if not isinstance(code, str) or not code.strip():
        return None
    if day is None:
        return Reservation(code.strip())
    if day := _planning_day(day):
        return Reservation(code.strip(), day)
    return None


def _date_matches(state, day):
    start = _planning_day(state.departure_date)
    if state.trip_mode == "single":
        return day == start
    end = _planning_day(state.return_date)
    return bool(start and end and start <= day <= end)


def _reservation_issue(state, booking):
    if booking.code in state.excluded_codes:
        return "excluded_place"
    if booking.code not in state.candidate_codes:
        return "not_a_candidate"
    if booking.day is not None and not _date_matches(state, booking.day):
        return "outside_trip_dates"
    return None


def _valid_reservations(state, bookings):
    valid = _union(booking for booking in bookings if booking and not _reservation_issue(state, booking))
    dated = {booking.code for booking in valid if booking.day is not None}
    return tuple(booking for booking in valid if booking.day is not None or booking.code not in dated)


def validate_invariants(state):
    """当集合不变量被破坏或预约引用无效时抛出 ValueError。"""
    if not set(state.must_visit_codes) <= set(state.candidate_codes):
        raise ValueError("must_visit_codes must belong to candidate_codes")
    excluded = set(state.excluded_codes)
    if any(excluded.intersection(getattr(state, field))
           for field in ("candidate_codes", "recommended_codes", "must_visit_codes")):
        raise ValueError("excluded_codes overlap active places")
    if any(_reservation(booking) != booking for booking in state.reservations):
        raise ValueError("invalid reservation")
    if _valid_reservations(state, state.reservations) != state.reservations:
        raise ValueError("reservations must refer to eligible places and dates")
    return True


def _apply_conditions(state, patch, uncertain, rejected):
    changes = {}
    for field, value in patch.items():
        if field in uncertain:
            continue
        if field == "trip_mode":
            value = value if value in ("single", "multiday") else None
        elif field in _SCALAR_FIELDS:
            value = _scalar(field, value)
        elif field in ("candidate_codes", "recommended_codes", "must_visit_codes",
                       "excluded_codes", "seed_order", "interest_tags", "rest_node_codes"):
            if isinstance(value, (list, tuple)) and all(isinstance(item, str) and item.strip() for item in value):
                value = _strings(value)
            else:
                value = None
        elif field == "rest_intervals":
            value = _rest_intervals(value)
        else:
            rejected.append(DraftIssue(field, "unknown_field"))
            continue
        if value is None:
            rejected.append(DraftIssue(field, "invalid_value"))
        else:
            changes[field] = value

    mode = changes.get("trip_mode", state.trip_mode)
    if "trip_mode" not in changes and "trip_mode" not in uncertain and any(changes.get(field) for field in _CROSS_DAY_FIELDS):
        mode = "multiday"
    if mode == "single":
        for field in _CROSS_DAY_FIELDS:
            if changes.pop(field, ""):
                rejected.append(DraftIssue(field, "single_day_field"))
    return mode, changes


def _apply_places(state, patch, *, additions, exclusions, restorations, toggles, rejected):
    new_exclusions = _union(patch.get("excluded_codes", ()), exclusions)
    restored = _without(restorations, new_exclusions)
    excluded = _union(_without(state.excluded_codes, restored), new_exclusions)
    candidates = _union(patch.get("candidate_codes", state.candidate_codes), additions, restored)
    old_recommendations, old_required = state.recommended_codes, state.must_visit_codes
    if "candidate_codes" in patch:
        removed = set(state.candidate_codes) - set(candidates) - set(excluded)
        old_recommendations = _without(old_recommendations, removed)
        old_required = _without(old_required, removed)
    recommendations = patch.get("recommended_codes", old_recommendations)
    required = patch.get("must_visit_codes", old_required)
    requested = {
        "candidate_codes": _union(patch.get("candidate_codes", ()), additions, restorations),
        "recommended_codes": patch.get("recommended_codes", ()),
        "must_visit_codes": patch.get("must_visit_codes", ()),
    }
    for field, codes in requested.items():
        rejected.extend(DraftIssue(field, "excluded_place", code) for code in codes if code in excluded)
    required = _without(required, excluded)
    candidates = _without(_union(candidates, required), excluded)
    for code in toggles:
        if code not in candidates:
            reason = "excluded_place" if code in excluded else "not_a_candidate"
            rejected.append(DraftIssue("must_visit_codes", reason, code))
        elif code in required:
            required = _without(required, (code,))
        else:
            required = (*required, code)
    return {
        "candidate_codes": candidates, "recommended_codes": _without(recommendations, excluded),
        "must_visit_codes": required, "excluded_codes": excluded,
        "seed_order": tuple(code for code in patch.get("seed_order", state.seed_order) if code in candidates),
    }


def _apply_reservations(state, confirmations, cancellations, rejected):
    cancellable_codes = set(state.candidate_codes) | {booking.code for booking in state.reservations}
    cancel_codes = set()
    cancel_bookings = set()
    for item in cancellations:
        booking = _reservation(item)
        if isinstance(item, str) and item.strip() in cancellable_codes:
            cancel_codes.add(item.strip())
        elif booking:
            cancel_bookings.add(booking)
        else:
            rejected.append(DraftIssue("reservations", "invalid_cancellation"))

    def cancelled(booking):
        return booking.code in cancel_codes or booking in cancel_bookings

    accepted = []
    for item in confirmations:
        if isinstance(item, str) and item in state.candidate_codes:
            booking = Reservation(item, state.departure_date or None) if state.trip_mode == "single" else Reservation(item)
        else:
            booking = _reservation(item)
        if booking is None:
            rejected.append(DraftIssue("reservations", "invalid_reservation"))
            continue
        reason = _reservation_issue(state, booking) or ("cancelled" if cancelled(booking) else None)
        if reason:
            rejected.append(DraftIssue("reservations", reason, booking.code, booking.day))
        else:
            accepted.append(booking)

    reservations = _valid_reservations(
        state, _union((replace(item, day=state.departure_date)
                       if item.day is None and state.trip_mode == "single" and state.departure_date else item
                       for item in state.reservations if not cancelled(item)), accepted),
    )
    removals = []
    for booking in _without(state.reservations, reservations):
        reason = _reservation_issue(state, booking)
        if reason is None:
            reason = "cancelled" if cancelled(booking) else "date_confirmed"
        removals.append(DraftIssue("reservations", reason, booking.code, booking.day))
    answered_codes = (cancel_codes | {booking.code for booking in accepted if booking.day is not None}
                      | {item.code for item in removals if item.reason in ("cancelled", "date_confirmed")})
    return reservations, tuple(removals), answered_codes


def _pending_confirmations(state):
    questions = () if state.pending_question is None else (state.pending_question,)
    questions = _union(questions, (PendingQuestion(slot) for slot in state.uncertain_fields
                                   if state.pending_question is None or state.pending_question.slot != slot))
    undated = tuple(item.code for item in state.reservations if item.day is None)
    return _union(questions, (PendingQuestion("reservations", undated),) if undated else ())


def _apply_question(state, proposed, uncertain, resolved, answered_codes, rejected):
    question = state.pending_question
    if proposed is not _UNSET:
        question = _question(proposed)
        if proposed is not None and question is None:
            rejected.append(DraftIssue("pending_question", "invalid_value"))
            question = state.pending_question
    elif question and question.slot == "reservations" and question.place_codes:
        remaining_codes = tuple(code for code in question.place_codes
                                if code in state.candidate_codes and code not in answered_codes)
        if remaining_codes:
            resolved.discard("reservations")
            question = replace(question, place_codes=remaining_codes)
        else:
            resolved.add("reservations")
            question = None
    elif question and question.slot in resolved:
        question = None
    if question and state.trip_mode == "single" and question.slot in _CROSS_DAY_FIELDS:
        question = None
    remaining = _union(_without(state.uncertain_fields, resolved), uncertain)
    if proposed is not None and question is None and remaining:
        question = PendingQuestion(remaining[0])
    return question, remaining


def transition_draft(
    state: DraftState, patch: Mapping | None = None, *,
    add_candidates=(), remove_candidates=(), replace_candidates=_UNSET,
    add_must_visit=(), remove_must_visit=(), exclude_places=(), restore_places=(),
    exclude=(), restore=(), toggle_must_visit=(),
    recommendation_action=None, recommendations=(),
    confirm_reservations=(), cancel_reservations=(),
    pending_question=_UNSET, uncertain_fields=(), query_facts=(),
) -> DraftTransition:
    """统一应用已裁决的草稿变更，并返回基于新状态生成的回执。

    内部补丁字段为标量快照，集合变更均采用增量指令；
    replace_candidates 显式重设候选并清理依赖项，restore 解除排除并加入候选；
    同轮新增排除优先于所有新增与恢复；取消预约可传景点编码（全清）或单条 Reservation。
    """
    validate_invariants(state)
    raw = dict(patch or {})
    if "trip_date" in raw:
        raw.setdefault("departure_date", raw.pop("trip_date"))
    if replace_candidates is not _UNSET:
        raw["candidate_codes"] = replace_candidates
    removed = _strings(remove_candidates)
    if removed:
        raw["candidate_codes"] = _without(_strings(raw.get("candidate_codes", state.candidate_codes)), removed)
    if add_must_visit or remove_must_visit:
        retained_required = state.must_visit_codes
        if "candidate_codes" in raw:
            retained_required = tuple(code for code in retained_required if code in raw["candidate_codes"])
        raw["must_visit_codes"] = _without(_union(retained_required, _strings(add_must_visit)),
                                            _union(_strings(remove_must_visit), removed))
    add_candidates = _without(_strings(add_candidates), removed)
    exclude = _union(_strings(exclude), _strings(exclude_places))
    restore = _union(_strings(restore), _strings(restore_places))
    if recommendation_action in ("recommend", "replace"):
        retained = state.candidate_codes if recommendation_action == "recommend" else _union(state.must_visit_codes, (item.code for item in state.reservations))
        proposed = _without(_strings(recommendations), state.excluded_codes)
        raw.update(candidate_codes=_union(retained, proposed),
                   must_visit_codes=state.must_visit_codes,
                   recommended_codes=_union(
                       tuple(code for code in state.recommended_codes if code in retained), proposed))
        restore = ()
    uncertain = _slots(uncertain_fields)
    rejected = []
    mode, edits = _apply_conditions(state, raw, uncertain, rejected)
    places = _apply_places(
        state, edits, additions=_strings(add_candidates), exclusions=_strings(exclude),
        restorations=_strings(restore), toggles=_strings(toggle_must_visit), rejected=rejected,
    )
    conditions = {field: edits[field] for field in (*_SCALAR_FIELDS, *_OPTIONAL_FIELDS,
                  "rest_intervals", "rest_node_codes") if field in edits}
    if mode == "single":
        conditions.update(dict.fromkeys(_CROSS_DAY_FIELDS, ""))
    next_state = replace(state, trip_mode=mode, **conditions, **places)
    confirmations = () if "reservations" in uncertain else _sequence(confirm_reservations)
    cancellations = () if "reservations" in uncertain else _sequence(cancel_reservations)
    reservations, removals, answered_codes = _apply_reservations(next_state, confirmations, cancellations, rejected)

    resolved = set(edits)
    if "candidate_codes" in edits:
        resolved.add("excluded_codes")
    if removed or set(_union(add_candidates, restore)) & set(next_state.candidate_codes):
        resolved.add("candidate_codes")
    if exclude or set(restore) - set(next_state.excluded_codes):
        resolved.add("excluded_codes")
    if add_must_visit or remove_must_visit:
        if (set(_strings(add_must_visit)) & set(next_state.must_visit_codes)
                or _strings(remove_must_visit)):
            resolved.add("must_visit_codes")
        elif "must_visit_codes" not in (patch or {}):
            resolved.discard("must_visit_codes")
    if set(_strings(toggle_must_visit)) & set(next_state.candidate_codes):
        resolved.add("must_visit_codes")
    if answered_codes and not any(
        issue.field == "reservations" for issue in rejected
    ):
        resolved.add("reservations")
    if mode != state.trip_mode:
        resolved.add("trip_mode")
    if mode == "single":
        resolved.update(_CROSS_DAY_FIELDS)
        uncertain = _without(uncertain, _CROSS_DAY_FIELDS)
    question, remaining = _apply_question(next_state, pending_question, uncertain, resolved, answered_codes, rejected)
    next_state = replace(next_state, reservations=reservations, uncertain_fields=remaining, pending_question=question)
    validate_invariants(next_state)
    changes = tuple(
        DraftChange(field.name, getattr(state, field.name), getattr(next_state, field.name))
        for field in fields(state) if getattr(state, field.name) != getattr(next_state, field.name)
    )
    if changes:
        next_state = replace(next_state, version=state.version + 1)
    return DraftTransition(
        next_state, changes, _pending_confirmations(next_state), _union(rejected), removals,
        tuple(deepcopy(_sequence(query_facts))),
    )


def _readiness_times(state, issues):
    times = {field: _scalar(field, getattr(state, field)) for field in _CLOCK_FIELDS}
    depart, deadline = times["depart"], times["deadline"]

    def check_window(start, end, field, reason):
        if start and end and start > end:
            issues.append(DraftIssue(field, reason))

    if state.trip_mode == "single":
        check_window(depart, deadline, "deadline", "time_order")
        return "", ""
    daily_depart, daily_deadline = (
        default if times[field] == "" else times[field]
        for field, default in zip(("daily_depart", "daily_deadline"), _DAILY_DEFAULTS)
    )
    for field, value in (("daily_depart", daily_depart), ("daily_deadline", daily_deadline)):
        if value is None:
            issues.append(DraftIssue(field, "invalid_value"))
    check_window(daily_depart, daily_deadline, "daily_deadline", "daily_time_order")
    check_window(depart, daily_deadline, "daily_deadline", "first_day_time_order")
    check_window(daily_depart, deadline, "deadline", "last_day_time_order")
    return daily_depart or "", daily_deadline or ""


def check_readiness(state: DraftState, *, reservation_requirements: Mapping[str, str]) -> DraftReadiness:
    """根据调用方提供的目录预约规则校验草稿生成前提。

    预约要求取值为 required、unknown 或 not_required；目录缺乏已核实规则时传入 unknown。
    """
    validate_invariants(state)
    required = _REQUIRED_FIELDS
    if state.trip_mode == "multiday":
        required += ("return_date", "lodging_code")
    missing = tuple(field for field in required if not getattr(state, field))
    issues = [DraftIssue(field, "invalid_value") for field in required
              if field in _SCALAR_FIELDS and _scalar(field, getattr(state, field)) is None]
    if state.trip_mode == "multiday":
        start, end = (_planning_day(getattr(state, field)) for field in _DATE_FIELDS)
        if start and end and not 2 <= (date.fromisoformat(end) - date.fromisoformat(start)).days + 1 <= _MAX_DAYS:
            issues.append(DraftIssue("return_date", "trip_length"))
        for field in ("origin_code", "lodging_code"):
            if (code := getattr(state, field)) in state.candidate_codes:
                issues.append(DraftIssue(field, "location_is_candidate", code))
    daily_depart, daily_deadline = _readiness_times(state, issues)
    pending = _pending_confirmations(state)
    uncertain = state.uncertain_fields
    if state.pending_question:
        uncertain = _union(uncertain, (state.pending_question.slot,))
    issues.extend(DraftIssue(slot, "confirmation_needed") for slot in uncertain if slot not in OPTIONAL_CONFIRMATION_FIELDS)

    booked = {booking.code for booking in state.reservations if booking.day is not None}
    undated = {booking.code for booking in state.reservations if booking.day is None}
    unverified = []
    for code in _without(state.candidate_codes, booked):
        requirement = reservation_requirements.get(code)
        if requirement == "required":
            reason = "reservation_date_required" if code in undated else "reservation_required"
            issues.append(DraftIssue("reservations", reason, code))
        elif requirement == "unknown":
            unverified.append(code)
    if unverified and (set(unverified) & set(state.must_visit_codes) or set(unverified) == set(state.candidate_codes)):
        issues.extend(DraftIssue("reservations", "requirement_unknown", code) for code in unverified)
    return DraftReadiness(missing, tuple(issues), pending, tuple(unverified), daily_depart, daily_deadline)
