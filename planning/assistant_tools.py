"""行程助手的工具协议定义与服务端参数校验。"""

import re
from collections.abc import Mapping
from dataclasses import fields, replace
from datetime import date, timedelta
from decimal import Decimal

from django import forms
from django.conf import settings
from django.utils import timezone
from django.utils.module_loading import import_string

from aiadapter import AiError
from aiadapter.errors import AiInFlight
from catalog import rules
from catalog.models import Tag
from catalog.presentation import planning_catalogs
from catalog.reservations import reservation_entry

from .assistant_draft import (
    DraftIssue, DraftState, PendingQuestion, Reservation, check_readiness, normalize_reservation_lines, transition_draft,
)
from .calc_adapter import _node_from, _window_resolution_for_version
from .errors import InvalidInput
from .assistant_turn import FIELD_LABELS, normalize_decision, uncertain_fields, read_only_draft_explanation
from .assistant_draft import OPTIONAL_CONFIRMATION_FIELDS
from .dates import planning_date


REQUIRED = {
    "trip_date": "出游日期",
    "origin_code": "出发地点",
    "depart": "出发时间",
    "deadline": "最晚返回",
    "budget_yuan": "单人门票预算",
    "candidate_codes": "想去的景点",
}
PLAN_FIELDS = (*REQUIRED, "must_visit_codes", "interest_tags", "reservation_preference")
UNCERTAIN_PLAN_FIELDS = tuple(FIELD_LABELS)
_DRAFT_VALUE_FIELDS = (*PLAN_FIELDS, "recommended_codes", "excluded_codes", "seed_order",
                       "rest_intervals", "rest_node_codes")
_DRAFT_DATE_FIELDS = ("return_date", "lodging_code", "daily_depart", "daily_deadline")
TOOLS = (
    "find_places", "find_trips", "update_plan",
    "adjust_remaining", "open_publish_preview",
    "chat",
    "batch",
    "use_saved_places",
)


class AssistantUnavailable(Exception):
    pass


def provider_available():
    provider = getattr(settings, "ITINERARY_ASSISTANT_PROVIDER", None)
    if provider == "planning.assistant_deepseek.interpret":
        from .ai_services import ai_status

        return ai_status()["live_available"]
    return bool(provider)


def catalog_for(trip):
    groups = planning_catalogs()
    if trip and trip.current_condition_id:
        dataset_id = trip.current_condition.origin.dataset_id
        group = next((item for item in groups if item["dataset"].pk == dataset_id), {})
        if group and trip.multiday_id:
            return {
                **group,
                "origins": [trip.current_condition.origin],
                "attractions": [place for place in group["attractions"] if place.code in trip.current_condition.candidate_codes],
            }
        return group
    if trip and trip.reference_order:
        match = next((group for group in groups if any(
            place.code in trip.reference_order for place in group["attractions"]
        )), None)
        if match:
            return match
    return groups[0] if groups else {}


def clock(seconds):
    if seconds is None:
        return ""
    hour, remainder = divmod(seconds, 3600)
    minute, second = divmod(remainder, 60)
    return f"{hour:02d}:{minute:02d}" + (f":{second:02d}" if second else "")


def catalog_ticket(version):
    return version.ticket_cents if version and version.ticket_status == "known" else None


def reservation_requirement(version):
    if version is None or version.requires_reservation_status == "unknown":
        return "unknown"
    return "required" if version.requires_reservation else "not_required"


def _reservation_notes(draft, places):
    candidates = set(draft.candidate_codes)
    confirmed = {item.code for item in draft.reservations if item.day or draft.trip_mode == "single"}
    pending = {"required": [], "unknown": []}
    for place in places:
        if place.code not in candidates or place.code in confirmed:
            continue
        requirement = reservation_requirement(place.version)
        if requirement in pending:
            pending[requirement].append(place.name)
    return pending


def trip_values(trip):
    if not trip:
        return {}
    condition = trip.current_condition
    if not condition:
        return {"trip_date": trip.trip_date.isoformat(), "candidate_codes": list(trip.reference_order)}
    return {
        "trip_date": trip.trip_date.isoformat(),
        "origin_code": condition.origin.code,
        "depart": clock(condition.depart_sod),
        "deadline": clock(condition.deadline_sod),
        "budget_yuan": str(condition.budget_cents // 100) + f".{condition.budget_cents % 100:02d}",
        "candidate_codes": condition.candidate_codes,
        "must_visit_codes": condition.must_visit_codes,
        "reservation_codes": condition.reserved_codes if condition.reservation_date == str(trip.trip_date) else [],
        "interest_tags": condition.interest_tags,
        "rest_intervals": condition.rest_intervals,
        "rest_node_codes": condition.rest_node_codes,
    }


def draft_state(session):
    return DraftState.from_session_dict(session.get("draft", session))


def project_draft(session, draft):
    """将同一份规范草稿投影给表单视图与工具协议使用。"""
    data = draft.to_session_dict()
    values = {key: data["departure_date" if key == "trip_date" else key]
              for key in _DRAFT_VALUE_FIELDS if data["departure_date" if key == "trip_date" else key]}
    dates = None
    if draft.trip_mode == "multiday":
        dates = {"departure_date": draft.departure_date, "return_date": draft.return_date}
        dates.update({key: data[key] for key in _DRAFT_DATE_FIELDS if data[key]})
        if lines := [f"{item.day} {item.code}" for item in draft.reservations if item.day]:
            dates["reservation_lines"] = lines
        if undated := [item.code for item in draft.reservations if item.day is None]:
            dates["undated_reservation_codes"] = undated
    elif draft.departure_date:
        values["reservation_codes"] = [item.code for item in draft.reservations if item.day]
    slots = list(draft.uncertain_fields)
    if draft.pending_question and draft.pending_question.slot not in slots:
        slots.append(draft.pending_question.slot)
    labels = {"departure_date": "departure_date" if dates else "trip_date",
              "reservations": "reservation_lines" if dates else "reservation_codes"}
    session.update(draft=data, values=values, uncertain_fields=[labels.get(slot, slot) for slot in slots])
    if "departure_date" in slots and draft.departure_date:
        session["date_before_clarification"] = draft.departure_date
    else:
        session.pop("date_before_clarification", None)
    if dates is None:
        session.pop("multiday", None)
    else:
        session["multiday"] = dates


def apply_planning_instruction(session, arguments, catalog, *, message=""):
    """将已裁决的工具提案转为显式草稿指令，不通过展示字典反向 diff 推导变更。"""
    before = draft_state(session)
    uncertain = uncertain_fields(arguments.get("uncertain_fields", []))
    allowed = tuple(key for key in PLAN_FIELDS if key not in ("candidate_codes", "must_visit_codes")) + ("seed_order",)
    patch = clean_fields({key: arguments[key] for key in allowed
                          if key in arguments and key not in uncertain}, catalog)
    if "departure_date" in arguments and "departure_date" not in uncertain:
        patch["trip_date"] = planning_date(arguments["departure_date"]).isoformat() if arguments["departure_date"] else ""
    if "trip_mode" in arguments and "trip_mode" not in uncertain:
        patch["trip_mode"] = arguments["trip_mode"]
    for key in _DRAFT_DATE_FIELDS:
        if key not in arguments or key in uncertain:
            continue
        value = arguments[key]
        if key == "return_date":
            patch[key] = planning_date(value).isoformat() if value else ""
        elif key == "lodging_code":
            locations = {p.code for group in ("origins", "attractions") for p in catalog.get(group, [])}
            if value and value not in locations:
                raise InvalidInput("请核对住宿附近的地点。")
            patch[key] = value or ""
        else:
            field = "depart" if key == "daily_depart" else "deadline"
            patch[key] = clean_fields({field: value}, catalog)[field]
    commands = {}
    place_codes = {p.code for p in catalog.get("attractions", [])}
    for name, slot in (
        ("add_candidates", "candidate_codes"), ("remove_candidates", "candidate_codes"),
        ("replace_candidates", "candidate_codes"), ("add_must_visit", "must_visit_codes"),
        ("remove_must_visit", "must_visit_codes"), ("exclude_places", "excluded_codes"),
        ("restore_places", "candidate_codes"),
    ):
        if name in arguments and slot not in uncertain and name not in uncertain:
            commands[name] = _choice_list(arguments[name], place_codes, FIELD_LABELS[slot])
    # 仅用户明确点名选择可恢复排除项，系统推荐不恢复排除项。
    selected = set(commands.get("add_candidates", ())) | set(commands.get("replace_candidates", ())) | set(commands.get("add_must_visit", ()))
    if arguments.get("recommendation_action") in ("recommend", "replace"):
        for name in ("add_candidates", "add_must_visit"):
            commands[name] = [code for code in commands.get(name, ()) if code not in before.excluded_codes]
        commands.pop("replace_candidates", None)
        commands.pop("restore_places", None)
    else:
        commands["restore_places"] = list(dict.fromkeys([*commands.get("restore_places", ()),
            *(code for code in selected if code in before.excluded_codes)]))
    # 单日/跨日模式统一由 transition_draft 判定，调用方直接消费结果。
    prepared = transition_draft(before, patch, **commands, uncertain_fields=uncertain).state
    lodging = prepared.lodging_code
    if lodging and lodging not in prepared.must_visit_codes:
        commands["remove_candidates"] = list(dict.fromkeys([*commands.get("remove_candidates", ()), lodging]))
    confirmations, cancellations = [], []
    for name, target in (("confirm_reservations", confirmations), ("cancel_reservations", cancellations)):
        if name not in arguments or any(field in uncertain for field in ("reservations", "reservation_codes", "reservation_lines")):
            continue
        entries = arguments[name]
        if not isinstance(entries, list) or any(not isinstance(item, str) for item in entries):
            raise InvalidInput("请核对预约景点与日期。")
        for item in entries:
            if item in place_codes:
                target.append(Reservation(item, prepared.departure_date or None)
                              if name == "confirm_reservations" and prepared.trip_mode == "single"
                              else Reservation(item) if name == "confirm_reservations" else item)
            else:
                lines = normalize_reservation_lines([item])
                if len(lines) != 1 or lines[0].split()[1] not in place_codes:
                    raise InvalidInput("请核对预约景点与日期。")
                target.append(lines[0])
    transition = transition_draft(before, patch, **commands, confirm_reservations=confirmations,
                                  cancel_reservations=cancellations, uncertain_fields=uncertain)
    transitions = [transition]
    draft = transition.state
    if draft.reservation_preference == "not_required":
        compatible = {p.code for p in catalog.get("attractions", [])
                      if reservation_requirement(p.version) == "not_required"}
        compatible.update(item.code for item in draft.reservations)
        if not set(draft.must_visit_codes) <= compatible:
            conflicts = set(draft.must_visit_codes) - compatible
            patch["reservation_preference"] = before.reservation_preference
            transition = transition_draft(before, patch, **commands, confirm_reservations=confirmations,
                                          cancel_reservations=cancellations, uncertain_fields=uncertain)
            transition = replace(transition, rejected=(*transition.rejected, *(
                DraftIssue("reservation_preference", "booking_conflict", code) for code in sorted(conflicts))))
            transitions = [transition]
            draft = transition.state
            compatible.update(draft.candidate_codes)
        filtered = transition_draft(draft, {
            key: [code for code in getattr(draft, key) if code in compatible]
            for key in ("candidate_codes", "recommended_codes", "seed_order")})
        draft = filtered.state
        transitions.append(filtered)
    undated = tuple(item.code for item in draft.reservations if item.day is None)
    question = draft.pending_question
    if undated and (not question or question.slot == "reservations"):
        transitions.append(transition_draft(draft, pending_question=PendingQuestion("reservations", undated)))
        draft = transitions[-1].state
    elif draft.trip_mode == "multiday" and not question and not draft.lodging_code:
        transitions.append(transition_draft(draft, pending_question=PendingQuestion("lodging_code")))
        draft = transitions[-1].state
    project_draft(session, draft)
    session.update(assisted=True)
    session.pop("pending", None)
    return replace(transition, state=draft, pending_confirmations=transitions[-1].pending_confirmations,
                   changes=tuple(item for result in transitions for item in result.changes),
                   removals=tuple(item for result in transitions for item in result.removals),
                   rejected=tuple(item for result in transitions for item in result.rejected))


def draft_readiness(draft, catalog):
    places = {place.code: reservation_requirement(place.version) for place in catalog.get("attractions", [])}
    readiness = check_readiness(draft, reservation_requirements=places)
    origins = {place.code for place in catalog.get("origins", [])}
    issues = [
        DraftIssue(field, "unavailable_place", code)
        for field, code, available in (
            ("origin_code", draft.origin_code, origins),
            ("lodging_code", draft.lodging_code, origins | places.keys()),
            *(("candidate_codes", code, places) for code in draft.candidate_codes),
        )
        if code and code not in available
    ]
    return replace(readiness, issues=(*readiness.issues, *issues),
                   conflict_messages=draft_conflicts(draft, catalog.get("attractions", [])))


def draft_conflicts(draft, places):
    from .conflicts import planning_conflicts

    if not draft.departure_date:
        return ()
    start = date.fromisoformat(draft.departure_date)
    end = date.fromisoformat(draft.return_date) if draft.trip_mode == "multiday" and draft.return_date else start
    if not 0 <= (end - start).days < 14:
        return ()

    def seconds(value):
        if not value:
            return None
        hour, minute, second = map(int, (value + ":00")[:8].split(":"))
        return hour * 3600 + minute * 60 + second

    days = []
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        depart = draft.depart if day == start else draft.daily_depart or "09:00:00"
        deadline = draft.deadline if day == end else draft.daily_deadline or "18:00:00"
        days.append((day, seconds(depart), seconds(deadline)))
    bookings = {}
    for booking in draft.reservations:
        if booking.day:
            bookings.setdefault(booking.code, []).append(booking.day)
    return planning_conflicts(
        places=[place for place in places if place.code in draft.candidate_codes], days=days,
        required=draft.must_visit_codes, bookings=bookings,
        budget_cents=int(Decimal(draft.budget_yuan) * 100) if draft.budget_yuan else None,
    )


def _readiness_labels(draft, readiness, places=()):
    def label(field):
        if field == "departure_date" and draft.trip_mode == "single":
            return REQUIRED["trip_date"]
        if field == "reservations":
            return "预约日期" if draft.trip_mode == "multiday" else "预约情况"
        return FIELD_LABELS.get(field, field)

    missing = [label(field) for field in readiness.missing_fields]
    details = list(readiness.conflict_messages)
    for issue in readiness.issues:
        if issue.reason == "confirmation_needed":
            missing.append(label(issue.field))
            if issue.field == "budget_yuan":
                retained = f"暂保留原预算{draft.budget_yuan} 元；" if draft.budget_yuan else ""
                details.append("预算口径或金额尚未确认：" + retained + "当前仅记录单人门票预算，不含住宿、餐饮和交通，"
                               "不支持不限预算，请确认新的单人门票预算金额。")
        elif issue.reason == "trip_length":
            if draft.return_date <= draft.departure_date:
                missing.append("晚于出发日期的返程日期")
            else:
                details.append("请选择 2 至 14 天的跨日行程。")
        elif issue.reason == "location_is_candidate":
            if issue.field == "lodging_code":
                name = next((place.name for place in places if place.code == draft.lodging_code), draft.lodging_code)
                details.append(f"「{name}」同时作为住宿参考点和候选/必去景点，请更换其他住宿参考点，或从候选/必去清单中移除该景点。")
            else:
                missing.append("不作为候选景点的出发地点")
        elif issue.reason in ("invalid_value", "unavailable_place"):
            details.append(f"请核对{label(issue.field)}。")
        elif issue.reason in _TIME_ISSUES:
            details.append(_TIME_ISSUES[issue.reason])
    return list(dict.fromkeys(missing)), list(dict.fromkeys(details))


_TIME_ISSUES = {
    "time_order": "出发时间不能晚于最晚返回时间。",
    "daily_time_order": "住宿地每日出发时间不能晚于每日最晚抵达住宿地的时间。",
    "first_day_time_order": "首日出发时间不能晚于抵达住宿地的截止时间。",
    "last_day_time_order": "返程日住宿地出发时间不能晚于最晚返回时间。",
}


def effective_multiday(draft):
    """读取表单有效默认值，但不将其标记为用户已确认陈述。"""
    from .multiday_views import MultiDayForm

    values, defaults = dict(draft), []
    for field in ("daily_depart", "daily_deadline"):
        if not values.get(field):
            values[field] = MultiDayForm.base_fields[field].initial.strftime("%H:%M:%S")
            defaults.append(field)
    return values, defaults


def wants_draft_explanation(message):
    return read_only_draft_explanation(message)


def explain_draft(state, *, query_reply=None):
    values = state["values"]
    dates = state.get("multiday")
    replies = ["目前已整理出游条件和候选景点，生成后才能看到具体路线。"]
    if dates:
        effective, defaults = effective_multiday(dates)
        if values.get("depart"):
            replies.append(f"首日 {dates.get('departure_date') or '日期待确认'} {values['depart'][:5]} 出发。")
        if values.get("deadline"):
            replies.append(f"返程日 {dates.get('return_date') or '日期待确认'} {values['deadline'][:5]} 前回到原起点。")
        start = effective["daily_depart"][:5] + ("（默认）" if "daily_depart" in defaults else "")
        end = effective["daily_deadline"][:5] + ("（默认）" if "daily_deadline" in defaults else "")
        replies.append(f"住宿地的常规起返时间为 {start} 出发、{end} 前返回；首日出发与末日返回分别按上面的时间处理。")
    elif values.get("depart") and values.get("deadline"):
        replies.append(f"当天 {values['depart'][:5]} 出发，{values['deadline'][:5]} 前返回。")
    if values.get("budget_yuan"):
        replies.append(f"单人门票预算为 {values['budget_yuan']} 元。")
    replies.append("生成时会按预约日期、开放时间、交通耗时和门票预算核算，保留你的必去要求。")
    previous_query = query_reply if query_reply is not None else next((turn.get("query_reply") for turn in reversed(state.get("chat_turns", [])[-12:])
                           if turn.get("query_reply")), "")
    if previous_query:
        replies.append("刚才的查询结果：" + previous_query)
    return "\n".join(replies)


def execution_context(trip):
    """序列化当前行程的只读 JSON 事实；计划时间不等同于实际执行进度。"""
    from catalog.models import Place
    from .services import pending_order
    condition = trip.current_condition
    remaining = pending_order(trip)
    visits = list(trip.visits.select_related("place"))
    now = timezone.localtime()
    positions = [condition.origin.code, *condition.candidate_codes]
    if trip.day_destination_id:
        positions.append(trip.day_destination.code)
    return {
        "trip_date": trip.trip_date.isoformat(),
        "server_time": now.strftime("%H:%M:%S") if now.date() == trip.trip_date else None,
        "reported_time": clock(trip.reported_current_sod) if trip.reported_current_sod is not None else None,
        "reported_location_code": trip.reported_location.code if trip.reported_location_id else None,
        "completed_codes": [visit.place.code for visit in visits if visit.result == "completed"],
        "departed_codes": [visit.place.code for visit in visits if visit.leave_sod is not None],
        "remaining_order": remaining,
        "skippable_codes": [code for code in remaining if code not in condition.must_visit_codes],
        "active_place_code": trip.current_activity_place.code if trip.current_activity_place_id else None,
        "estimated_leave": clock(trip.estimated_leave_sod) if trip.estimated_leave_sod is not None else None,
        "position_choices": [{"code": place.code, "name": place.name} for place in
                             Place.objects.filter(code__in=positions).order_by("code")],
        "payments": [{"place_code": payment.place.code, "amount_cents": payment.amount_cents,
                      "amount_known": payment.amount_known} for payment in trip.payments.select_related("place")],
    }


def interpret(*, user, trip, message, values, catalog, request_key, recent_messages=(),
              date_before_clarification="", multiday=None, chat_turns=(), pending_fields=(), pending_question=None):
    """助手模型提供方为可调用对象或点路径字符串。

    接收 JSON 友好上下文与服务端用户/行程标识用于预算记账，返回 {"tool": name, "arguments": {...}}，
    遇到可预期不可用时抛出 AssistantUnavailable。
    """
    provider = getattr(settings, "ITINERARY_ASSISTANT_PROVIDER", None)
    if not provider:
        raise AssistantUnavailable
    if isinstance(provider, str):
        provider = import_string(provider)
    context = {
        "today": timezone.localdate().isoformat(),
        "trip_status": trip.status if trip else None,
        "conditions": {field: values[field] for field in (*PLAN_FIELDS, "recommended_codes", "reservation_codes", "seed_order", "excluded_codes")
                       if field in values},
        "recent_messages": list(recent_messages),
        "pending_fields": list(pending_fields),
        "pending_question": pending_question,
        "conversation": [
            item for turn in chat_turns[-12:] for item in (
                {"role": "user", "content": turn["user"]},
                {"role": "assistant", "content": turn["reply"]},
            )
        ],
        "origins": [{"code": p.code, "name": "五一广场附近" if p.code == "CS-START-PRESET-01" else p.name,
                     "aliases": ["五一广场", "五一", p.name] if p.code == "CS-START-PRESET-01" else []}
                    for p in catalog.get("origins", [])],
        "places": [{"code": p.code, "name": p.name, "tags": [tag.name for tag in p.tags.all()],
                    "ticket_cents": catalog_ticket(p.version),
                    "reservation": reservation_requirement(p.version)}
                   for p in catalog.get("attractions", [])],
        "interest_tags": list(Tag.objects.filter(is_active=True).values_list("name", flat=True)),
        "tools": [name for name in TOOLS if name != "batch"],
    }
    from .models import CandidateEntry
    context["saved_places_count"] = CandidateEntry.objects.filter(owner=user).count()
    if date_before_clarification:
        context["date_before_clarification"] = date_before_clarification
    if multiday:
        context["multiday"], context["default_fields"] = effective_multiday(multiday)
    if trip and trip.multiday_id:
        context["multiday_child"] = True
    recent_query = next((turn.get("query_reply") for turn in reversed(chat_turns[-12:]) if turn.get("query_reply")), "")
    if recent_query:
        context["recent_query_result"] = recent_query
    if trip and trip.status == "in_progress":
        context["execution"] = execution_context(trip)
    try:
        result = provider(message=message, context=context, user=user,
                          trip_id=trip.pk if trip else None, request_key=request_key)
    except AiInFlight:
        raise
    except (AiError, TimeoutError, ConnectionError) as exc:
        raise AssistantUnavailable from exc
    if not isinstance(result, dict) or result.get("tool") not in TOOLS or not isinstance(result.get("arguments"), dict):
        raise InvalidInput("助手暂时无法识别这个请求，请换个说法。")
    result = normalize_decision(result, message=message, context=context)
    return result["tool"], result["arguments"]


def _choice_list(raw, allowed, label):
    if not isinstance(raw, list) or any(not isinstance(item, str) or item not in allowed for item in raw):
        raise InvalidInput(f"请重新确认{label}。")
    return list(dict.fromkeys(raw))


def clean_fields(raw, catalog):
    """统一校验结构化助手提案与表单提交值。"""
    origin_codes = [p.code for p in catalog.get("origins", [])]
    place_codes = [p.code for p in catalog.get("attractions", [])]
    tags = list(Tag.objects.filter(is_active=True).values_list("name", flat=True))
    fields = {
        "trip_date": forms.DateField(required=False, input_formats=["%Y-%m-%d"]),
        "origin_code": forms.ChoiceField(required=False, choices=[(code, code) for code in origin_codes]),
        "depart": forms.TimeField(required=False, input_formats=["%H:%M", "%H:%M:%S"]),
        "deadline": forms.TimeField(required=False, input_formats=["%H:%M", "%H:%M:%S"]),
        "budget_yuan": forms.DecimalField(required=False, min_value=0, max_digits=10, decimal_places=2),
        "reservation_preference": forms.ChoiceField(required=False, choices=(("not_required", "免预约"), ("any", "不限"))),
    }
    cleaned = {}
    for key, field in fields.items():
        if key not in raw:
            continue
        try:
            value = field.clean(raw[key])
        except (forms.ValidationError, TypeError, ValueError, OverflowError) as exc:
            raise InvalidInput(f"请检查{REQUIRED.get(key, '预约偏好')}。") from exc
        if key == "trip_date" and value:
            value = planning_date(value)
        cleaned[key] = "" if value is None else str(value)
    for key, allowed, label in (
        ("candidate_codes", place_codes, "候选景点"),
        ("must_visit_codes", place_codes, "必去景点"),
        ("reservation_codes", place_codes, "预约景点"),
        ("interest_tags", tags, "兴趣偏好"),
        ("recommended_codes", place_codes, "推荐景点"),
        ("seed_order", place_codes, "景点顺序"),
        ("excluded_codes", place_codes, "已移除景点"),
    ):
        if key in raw:
            cleaned[key] = _choice_list(raw[key], allowed, label)
    return cleaned


def chat_values(values):
    """读取候选景点投影，推荐项已包含在规范草稿中。"""
    return dict(values)


def missing_conditions(values):
    return [label for key, label in REQUIRED.items() if not values.get(key)]


def blocking_fields(state):
    """可选偏好不阻断有效规划，也不触发强制追问。"""
    return [key for key in uncertain_fields(state.get("uncertain_fields", [])) if key not in OPTIONAL_CONFIRMATION_FIELDS]


def pending_labels(state):
    return list(dict.fromkeys(
        "出发日期" if key == "trip_date" and state.get("multiday") else FIELD_LABELS[key]
        for key in blocking_fields(state)
    ))


def change_summary(before, after, catalog=None):
    names = {p.code: p.name for group in ("origins", "attractions")
             for p in (catalog or {}).get(group, [])}
    names["CS-START-PRESET-01"] = "五一广场附近"
    def value(item):
        if isinstance(item, (tuple, list)):
            return "、".join(value(part) for part in item) or "无"
        if isinstance(item, Reservation):
            return names.get(item.code, item.code) + "（" + (item.day or "日期待确认") + "）"
        return names.get(str(item), str(item)) if item else "无"
    labels = {**FIELD_LABELS, "reservations": "预约情况", "rest_intervals": "休息时段",
              "rest_node_codes": "休息地点"}
    def display(field, item):
        if field == "reservation_preference":
            return {"not_required": "仅选免预约", "any": "不限预约", "": "无"}.get(item, value(item))
        if item and field in ("depart", "deadline", "daily_depart", "daily_deadline"):
            return item.removesuffix(":00") if len(item) == 8 else item
        if item and field == "budget_yuan":
            return str(item) + " 元"
        return value(item)

    changes = []
    for field in fields(before):
        old, new = getattr(before, field.name), getattr(after, field.name)
        if old == new or field.name in ("version", "pending_question", "uncertain_fields"):
            continue
        if field.name == "trip_mode":
            changes.append("行程类型改为" + ("跨日" if new == "multiday" else "单日"))
        else:
            label = labels.get(field.name, field.name)
            if field.name == "departure_date" and after.trip_mode == "single":
                label = "出游日期"
            previous = "（原为" + display(field.name, old) + "）" if old else ""
            changes.append(label + "改为" + display(field.name, new) + previous)
    return "已更新，" + "、".join(changes) + "。" if changes else ""


def apply_recommendations(state, catalog, action):
    """基于公开景点目录响应用户的推荐请求。

    返回结果仅作为候选景点，不代表已完成路线核算或预约确认。
    """
    if action not in {"recommend", "replace", "relax"}:
        return []
    draft = draft_state(state)
    selected = list(draft.candidate_codes)
    required = list(draft.must_visit_codes)
    excluded = set(draft.excluded_codes)
    lodging = draft.lodging_code
    start = planning_date(draft.departure_date) if draft.departure_date else None
    end = planning_date(draft.return_date) if draft.return_date else start
    count = max(1, min(14, (end - start).days + 1)) if start and end else 1
    days = [start + timedelta(days=i) for i in range(count)] if start else []
    budget = Decimal(draft.budget_yuan) * 100 if draft.budget_yuan else None
    interests = set(draft.interest_tags)
    committed = set(required) | {item.code for item in draft.reservations}
    retained = selected if action == "recommend" else [code for code in selected if code in committed]
    by_code = {place.code: place for place in catalog.get("attractions", [])}
    if budget is not None:
        retained_tickets = [catalog_ticket(by_code[code].version) for code in committed if code in by_code]
        budget = max(Decimal(0), budget - sum(ticket or 0 for ticket in retained_tickets))
        if any(ticket is None for ticket in retained_tickets):
            budget = Decimal(0)
    choices = []
    for place in catalog.get("attractions", []):
        if place.code in excluded or place.code == lodging or place.code in retained:
            continue
        version = place.version
        ticket = catalog_ticket(version)
        requirement = reservation_requirement(version)
        if ticket is None or (budget is not None and ticket > budget) or requirement == "unknown":
            continue
        if draft.reservation_preference == "not_required" and requirement != "not_required":
            continue
        if days and not any(
            _window_resolution_for_version(version, day).get("status") in {"known", "not_applicable"}
            and not rules.closure_reason(closure_rules=version.closure_rules, place_name=place.name, trip_date=day)
            for day in days
        ):
            continue
        tags = {tag.name for tag in place.tags.all()}
        choices.append((action == "replace" and place.code in selected,
                        -(len(interests & tags)), requirement != "not_required", ticket, place.code))
    choices.sort()
    limit = len(retained) + 3 if action == "recommend" else 3
    if action == "relax":
        keep = [code for code in selected if code in committed]
        keep.extend(code for code in selected if code not in committed and len(keep) < max(1, len(committed), min(3, len(selected) - 1)))
        if set(keep) == set(selected):
            return ["这轮尚未减少景点，至少保留一处；必去和已预约景点会保留。"]
        transition = transition_draft(draft, {"candidate_codes": keep, "recommended_codes": []})
        project_draft(state, transition.state)
        return [f"已将本次候选从 {len(selected)} 处减少到 {len(keep)} 处，必去和已预约景点保留；生成后可查看实际安排。"]
    proposed = []
    for *_, ticket, code in choices:
        if len(retained) + len(proposed) >= max(limit, len(required)):
            break
        if budget is not None and ticket > budget:
            continue
        proposed.append(code)
        if budget is not None:
            budget -= ticket
    transition = transition_draft(draft, recommendation_action=action, recommendations=proposed)
    project_draft(state, transition.state)
    return (["已根据现有资料补上推荐候选，预约情况会在下方标明。"] if proposed else
            ["当前条件下没有找到合适的新推荐候选，请调整预算或告诉我想去的景点。"])


def multiday_bookings(dates, candidates):
    bookings = {}
    if not dates.get("departure_date") or not dates.get("return_date"):
        return bookings
    for line in normalize_reservation_lines(dates.get("reservation_lines", ())):
        day, code = line.split()
        if code not in candidates:
            continue
        if dates["departure_date"] <= day <= dates["return_date"]:
            bookings.setdefault(code, []).append(day)
    return {code: list(dict.fromkeys(days)) for code, days in bookings.items()}


def undated_reservations(dates, values, places):
    candidates = set(chat_values(values).get("candidate_codes", [])) - {dates.get("lodging_code")}
    pending = set(dates.get("undated_reservation_codes", [])) - multiday_bookings(dates, candidates).keys()
    return [place for place in places if place.code in candidates & pending
            and reservation_requirement(place.version) == "required"]


def reservation_receipt(before, after, places):
    def bookings(state):
        values = state["values"]
        candidates = chat_values(values).get("candidate_codes", [])
        if dates := state.get("multiday"):
            return multiday_bookings(dates, set(candidates) - {dates.get("lodging_code")})
        return {code: [values["trip_date"]] for code in values.get("reservation_codes", []) if code in candidates}

    previous, current = bookings(before), bookings(after)
    entries = []
    for place in places:
        added = [day for day in current.get(place.code, []) if day not in previous.get(place.code, [])]
        if added:
            entries.append(f"{place.name}（{'、'.join(added)}）")
    if not entries:
        return ""
    return "\n".join(("已确认预约：" + "、".join(entries) + "。",
                      *draft_conflicts(draft_state(after), places)))


def _multiday_reply(state, places, draft, readiness, missing, details):
    dates = state["multiday"]
    pending = _reservation_notes(draft, places)
    labels = []
    for field, label in (("departure_date", "出发"), ("return_date", "返程")):
        if dates[field]:
            day = date.fromisoformat(dates[field])
            labels.append(f"{day.month}月{day.day}日{label}")
    replies = ["已记下" + "，".join(labels) + "。"] if labels else []
    if missing:
        replies.append("还需要" + "、".join(missing) + "。")
    replies.extend(details)
    undated = [place.name for place in undated_reservations(dates, state["values"], places)]
    required = [name for name in pending["required"] if name not in undated]
    if required:
        replies.append("、".join(required) + "需预约，目前尚未确认。")
    if pending["unknown"]:
        replies.append("、".join(pending["unknown"]) + "的预约要求待核实。")
    if undated:
        replies.append("已记录" + "、".join(undated) + "已预约，请补充各自的预约日期。")
    if required or pending["unknown"]:
        replies.append("如果已预约，请告诉我景点名称和对应的预约日期。也可以换成无需预约的景点。")
        if readiness.ready:
            replies.append("也可以先用其他景点生成路线。")
    elif readiness.ready:
        replies.append("安排整理好了，可以生成路线。")
    return "\n".join(replies)


def planning_reply(state, catalog, draft, readiness):
    places = catalog.get("attractions", [])
    missing, details = _readiness_labels(draft, readiness, places)
    if state.get("multiday"):
        return _multiday_reply(state, places, draft, readiness, missing, details)
    pending = _reservation_notes(draft, places)
    if readiness.ready and not any(pending.values()):
        return "安排整理好了。你可以生成路线，也可以接着告诉我想改什么。"
    replies = []
    other_missing = missing
    if "出游日期" in missing and state.get("date_before_clarification"):
        earlier = date.fromisoformat(state["date_before_clarification"])
        weekday = "一二三四五六日"[earlier.weekday()]
        label = f"{earlier.month}月{earlier.day}日（周{weekday}）"
        latest = (state.get("recent_messages") or [""])[-1]
        day = re.search(r"(?<![0-9])([1-9]|[12][0-9]|3[01])\s*[号日]", latest)
        if day and int(day[1]) != earlier.day:
            replies.append(f"你想保留{label}，还是改成{day[1]}号？如果要改，请告诉我几月。")
        else:
            replies.append(f"之前的出游日期是{label}。你想保留这天，还是改成其他日期？")
        other_missing = [item for item in missing if item != "出游日期"]
    if other_missing:
        replies.append("还需要" + "、".join(other_missing) + "。")
    replies.extend(details)
    if "出发地点" in missing:
        origin_names = ["五一广场附近" if place.code == "CS-START-PRESET-01" else place.name
                        for place in catalog.get("origins", [])]
        if len(origin_names) == 1:
            replies.append(f"请回复「从{origin_names[0]}出发」以确认起点。")
        elif origin_names:
            replies.append("请从这些起点中选一个：" + "、".join(origin_names) + "。")
    if "想去的景点" in missing:
        replies.append("景点也可以交给我推荐。")
    undated = {item.code for item in draft.reservations if item.day is None}
    if undated:
        names = [place.name for place in places if place.code in undated]
        replies.append("已记录" + "、".join(names) + "已预约，请补充出游日期。")
    if pending["required"]:
        replies.append("、".join(pending["required"]) + "需预约，目前尚未确认。")
    if pending["unknown"]:
        replies.append("、".join(pending["unknown"]) + "的预约要求待核实。")
    if any(pending.values()):
        if any(issue.field == "reservations" and issue.code for issue in readiness.issues):
            replies.append("请先确认预约，或换成无需预约的景点。")
        else:
            replies.append("如果已经预约，可以告诉我景点名称，也可以让我换成无需预约的景点。")
        if readiness.ready:
            replies.append("也可以先用其他景点生成路线。")
    return "\n".join(replies)


def find_places(arguments):
    from catalog.models import Place

    query = arguments.get("query")
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 80:
        raise InvalidInput("请告诉助手你想查哪个景点。")
    day = None
    if arguments.get("trip_date"):
        try:
            day = date.fromisoformat(str(arguments["trip_date"]))
        except ValueError as exc:
            raise InvalidInput("请确认想查询的日期。") from exc
    matches = Place.objects.filter(kind="attraction", is_enabled=True)
    exact = matches.filter(code__iexact=query.strip()).first()
    places = [exact] if exact else list(matches.filter(name__icontains=query.strip()).order_by("name", "code")[:12])
    rows = []
    for place in places:
        version = place.latest_version()
        if version is None:
            rows.append({"place": place, "reservation_entry": reservation_entry(place)})
            continue
        resolution = _window_resolution_for_version(version, day)
        from catalog.validity import reference_needs_review
        needs_review = reference_needs_review(resolution)
        closed = "" if needs_review else rules.closure_reason(closure_rules=version.closure_rules, place_name=place.name, trip_date=day)
        node = _node_from(place, version, window_resolution=resolution)
        hours = "、".join(f"{clock(slot.start_sod)}–{clock(slot.end_sod)}" for slot in node.open_windows
                         if node.open_windows_status == "known")
        reservation = {"unknown": "待核实", "required": "需要预约", "not_required": "无需预约"}[
            reservation_requirement(version)
        ]
        rows.append({
            "place": place, "day": day, "hours": "资料待重新核验" if needs_review else closed or hours or "待核实",
            "ticket": version.ticket_cents if version.ticket_status != "unknown" else None,
            "reservation": reservation, "source_date": version.source_date,
            "reservation_entry": reservation_entry(place),
        })
    return rows
