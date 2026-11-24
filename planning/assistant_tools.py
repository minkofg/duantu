"""The itinerary assistant's provider contract and server-side tool validation."""

import re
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

from .calc_adapter import _node_from, _window_resolution_for_version
from .errors import InvalidInput
from .assistant_turn import FIELD_LABELS, uncertain_fields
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
TOOLS = (
    "find_places", "find_trips", "plan_trip", "revise_trip",
    "adjust_remaining", "open_publish_preview", "explain_multiday_request",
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


def reservation_review(values, places):
    candidates = set(chat_values(values).get("candidate_codes", []))
    confirmed = set(values.get("reservation_codes", []))
    must = set(values.get("must_visit_codes", []))
    pending = {"required": [], "unknown": []}
    pending_codes = set()
    for place in places:
        if place.code not in candidates or place.code in confirmed:
            continue
        requirement = reservation_requirement(place.version)
        if requirement in pending:
            pending[requirement].append(place.name)
            pending_codes.add(place.code)
    blocked = bool(pending_codes and (must & pending_codes or candidates <= pending_codes))
    return pending, blocked


BOOKED = r"(?:预约好了|预约了|约好了|预约成功了?|(?:已经|已)预约)"
ALL_BOOKED = re.compile(
    rf"(?:这些景点|(?:这|那)(?P<count>[一二两三四五六七八九\d]+)(?:个|处)(?:景点)?|"
    rf"(?:要|需要)预约的(?:景点)?)?(?:我)?(?:已经|已)?(?:全部都|全都|都|全部|全)(?:已经|已)?{BOOKED}"
)


def confirm_required_reservations(message, state, places):
    """Resolve standalone booking confirmations against the candidates already shown."""
    text = message.rstrip("。！!.").strip()
    values = state["values"]
    dates = state.get("multiday") or {}
    candidates = set(chat_values(values).get("candidate_codes", []))
    required = [place for place in places if place.code in candidates and place.code != dates.get("lodging_code")
                and reservation_requirement(place.version) == "required"]
    bulk = ALL_BOOKED.fullmatch(text)
    if bulk:
        count = bulk["count"]
        if count:
            numbers = {digit: number for number, digit in enumerate("〇一二三四五六七八九")}
            numbers["两"] = 2
            expected = int(count) if count.isdecimal() else numbers.get(count)
            confirmed = multiday_bookings(dates, candidates) if dates else values.get("reservation_codes", [])
            pending = [place for place in required if place.code not in confirmed]
            if expected == len(pending):
                required = pending
            elif expected != len(required):
                raise InvalidInput("请告诉我已预约的景点名称。")
        codes = [place.code for place in required]
    else:
        codes = []
        for place in required:
            name = re.escape(place.name)
            if re.fullmatch(rf"(?:我)?(?:{name}(?:我)?(?:已经|已)?{BOOKED}|(?:已经|已)?{BOOKED}{name})", text):
                codes.append(place.code)
        if not codes:
            return None
    if not candidates:
        raise InvalidInput("先告诉我这次想去哪些景点，再确认预约。")
    if not codes:
        raise InvalidInput("当前没有明确需要预约的景点。如果你已预约了某处，请告诉我景点名称。")
    if not values.get("trip_date") or set(blocking_fields(state)) & {"trip_date", "departure_date", "return_date"}:
        raise InvalidInput("先告诉我出游日期，再确认预约。")
    if dates:
        return "explain_multiday_request", {"undated_reservation_codes": codes}
    return "plan_trip", {"reservation_codes": list(dict.fromkeys([*values.get("reservation_codes", []), *codes]))}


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


def effective_multiday(draft):
    """Use the form's effective defaults without marking them as user statements."""
    from .multiday_views import MultiDayForm

    values, defaults = dict(draft), []
    for field in ("daily_depart", "daily_deadline"):
        if not values.get(field):
            values[field] = MultiDayForm.base_fields[field].initial.strftime("%H:%M:%S")
            defaults.append(field)
    return values, defaults


def wants_draft_explanation(message):
    return bool(re.search(r"为什么(?:这么|这样).*?(?:安排|规划)|解释.*?(?:安排|思路)|说说.*?(?:安排思路|规划思路)", message))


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
    """JSON facts from this owned trip; planned times are not actual progress."""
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
              date_before_clarification="", multiday=None, chat_turns=(), pending_fields=()):
    """Provider is a Django callable or dotted path, configured separately.

    It receives a JSON-friendly context plus server-side user/trip identifiers
    for budget accounting. Its only output is {"tool": name, "arguments": {...}}.
    It raises AssistantUnavailable for a handled provider outage.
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
        "conversation": [
            item for turn in chat_turns[-2:] for item in (
                {"role": "user", "content": turn["user"]},
                {"role": "assistant", "content": turn["reply"]},
            )
        ],
        "origins": [{"code": p.code, "name": p.name,
                     "aliases": ["五一广场附近", "五一广场", "五一"] if p.code == "CS-START-PRESET-01" else []}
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
    if re.fullmatch(r"(?:我)?(?:(?:全部都|全都|都|全部|还)?(?:没|没有|未)预约(?:成功)?(?:过|了)?|"
                    r"(?:不需要|无需|免|不用)预约的(?:景点)?)", message.rstrip("。！!.").strip()):
        calls = result["arguments"].get("calls", []) if result["tool"] == "batch" else [result]
        for call in calls:
            for field in ("reservation_codes", "reservation_lines"):
                call["arguments"].pop(field, None)
    return result["tool"], result["arguments"]


def _choice_list(raw, allowed, label):
    if not isinstance(raw, list) or any(not isinstance(item, str) or item not in allowed for item in raw):
        raise InvalidInput(f"请重新确认{label}。")
    return list(dict.fromkeys(raw))


def clean_fields(raw, catalog):
    """Validate structured assistant suggestions and submitted form values alike."""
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


def merge_values(values, patch):
    updated = {**values, **patch}
    if updated.get("trip_date") != values.get("trip_date"):
        updated["reservation_codes"] = []
    return updated


def plan_suggestion(arguments, values, catalog):
    allowed = (*PLAN_FIELDS, "recommended_codes", "seed_order", "reservation_codes", "excluded_codes")
    uncertain = uncertain_fields(arguments.get("uncertain_fields", []))
    patch = clean_fields({key: arguments[key] for key in allowed if key in arguments
                          and key not in uncertain}, catalog)
    if patch.get("must_visit_codes"):
        candidates = patch.get("candidate_codes", chat_values(values).get("candidate_codes", []))
        patch["candidate_codes"] = list(dict.fromkeys([*candidates, *patch["must_visit_codes"]]))
    if "candidate_codes" in patch:
        patch.setdefault("recommended_codes", [])
    updated = merge_values(values, patch)
    if "candidate_codes" in patch or "must_visit_codes" in patch:
        readded = set(patch.get("candidate_codes", []) + patch.get("must_visit_codes", []))
        updated["excluded_codes"] = [code for code in updated.get("excluded_codes", []) if code not in readded]
    excluded = set(updated.get("excluded_codes", []))
    for key in ("candidate_codes", "recommended_codes", "seed_order"):
        if key in updated:
            updated[key] = [code for code in updated[key] if code not in excluded]
    if updated.get("reservation_preference") == "not_required":
        allowed = {place.code for place in catalog.get("attractions", [])
                   if place.code not in excluded and reservation_requirement(getattr(place, "version", None) or place.latest_version()) == "not_required"}
        required = set(updated.get("must_visit_codes", []))
        if not required <= allowed:
            raise InvalidInput("必去景点中有需要预约或预约规则待核实的场馆，请先确认要保留哪些必去景点。")
        for key in ("candidate_codes", "recommended_codes", "seed_order"):
            if key in updated:
                updated[key] = [code for code in updated[key] if code in allowed]
        if not updated.get("candidate_codes") and not updated.get("recommended_codes"):
            updated["recommended_codes"] = [place.code for place in catalog.get("attractions", []) if place.code in allowed]
    if "reservation_codes" in patch:
        candidates = chat_values(updated).get("candidate_codes", [])
        if patch["reservation_codes"] and not updated.get("trip_date"):
            raise InvalidInput("先告诉我出游日期，再确认预约。")
        if not set(patch["reservation_codes"]) <= set(candidates):
            raise InvalidInput("请确认预约的是本次行程里的哪处景点。")
        updated["reservation_codes"] = patch["reservation_codes"]
    elif "candidate_codes" in patch or "recommended_codes" in patch:
        updated["reservation_codes"] = [code for code in updated.get("reservation_codes", [])
                                        if code in chat_values(updated).get("candidate_codes", [])]
    return updated


def chat_values(values):
    if values.get("recommended_codes"):
        codes = list(dict.fromkeys([*values.get("candidate_codes", []), *values["recommended_codes"]]))
        return {**values, "candidate_codes": codes}
    return values


def missing_conditions(values):
    return [label for key, label in REQUIRED.items() if not values.get(key)]


def blocking_fields(state):
    """Optional interests can improve ranking, but never prevent a valid plan."""
    return [key for key in uncertain_fields(state.get("uncertain_fields", [])) if key != "interest_tags"]


def pending_labels(state):
    return list(dict.fromkeys(
        "出发日期" if key == "trip_date" and state.get("multiday") else FIELD_LABELS[key]
        for key in blocking_fields(state)
    ))


def remember_uncertainty(state, arguments):
    uncertain = set(uncertain_fields(arguments.get("uncertain_fields", [])))
    pending = set(uncertain_fields(state.get("uncertain_fields", [])))
    provided = set(arguments).intersection(FIELD_LABELS).difference(uncertain)
    if "trip_date" in provided:
        provided.add("departure_date")
    if "departure_date" in provided:
        provided.add("trip_date")
    pending.difference_update(provided)
    pending.update(uncertain)
    if arguments.get("trip_mode") == "single":
        pending.difference_update(("return_date", "lodging_code", "daily_depart", "daily_deadline", "reservation_lines"))
    state["uncertain_fields"] = sorted(pending)


def change_summary(before, after, before_dates, after_dates):
    changes = []
    if before_dates and not after_dates:
        changes.append("行程类型改为单日")
    for field in ("trip_date", "depart", "deadline", "budget_yuan"):
        previous, current = before.get(field), after.get(field)
        if not previous or not current or previous == current:
            continue
        if field == "budget_yuan":
            if Decimal(previous) == Decimal(current):
                continue
            value = current + "元"
        elif field in ("depart", "deadline"):
            value = current[:5]
        else:
            value = current
        changes.append(FIELD_LABELS[field] + "改为" + value)
    if before_dates and after_dates and before_dates.get("return_date") != after_dates.get("return_date"):
        if after_dates.get("return_date"):
            changes.append("返程日期改为" + after_dates["return_date"])
    return "已更新，" + "、".join(changes) + "。" if changes else ""


def multiday_dates(arguments):
    dates = {}
    for field in ("departure_date", "return_date"):
        raw = arguments.get(field)
        dates[field] = planning_date(raw).isoformat() if raw else ""
    return dates


def apply_recommendations(state, catalog, action):
    """Fulfil an explicit recommendation request with the same public venue data.

    These are candidates, not a calculated route or a claim that bookings exist.
    """
    if action not in {"recommend", "replace", "relax"}:
        return []
    values = state["values"]
    selected = chat_values(values).get("candidate_codes", [])
    if action == "recommend" and selected:
        return []
    required = list(values.get("must_visit_codes", []))
    excluded = set(values.get("excluded_codes", []))
    dates = state.get("multiday", {})
    lodging = dates.get("lodging_code")
    start = planning_date(values["trip_date"]) if values.get("trip_date") else None
    end = planning_date(dates.get("return_date")) if dates.get("return_date") else start
    count = max(1, min(14, (end - start).days + 1)) if start and end else 1
    days = [start + timedelta(days=i) for i in range(count)] if start else []
    budget = Decimal(values["budget_yuan"]) * 100 if values.get("budget_yuan") not in (None, "") else None
    interests = set(values.get("interest_tags", []))
    choices = []
    for place in catalog.get("attractions", []):
        if place.code in excluded or place.code == lodging:
            continue
        version = place.version
        ticket = catalog_ticket(version)
        requirement = reservation_requirement(version)
        if ticket is None or (budget is not None and ticket > budget) or requirement == "unknown":
            continue
        if values.get("reservation_preference") == "not_required" and requirement != "not_required":
            continue
        if days and not any(_window_resolution_for_version(version, day).get("status") in {"known", "not_applicable"} for day in days):
            continue
        tags = {tag.name for tag in place.tags.all()}
        choices.append((-(len(interests & tags)), requirement != "not_required", ticket, place.code))
    choices.sort()
    limit = 3
    if action == "relax":
        keep = [code for code in selected if code in required]
        keep.extend(code for code in selected if code not in required and len(keep) < max(len(required), min(3, len(selected) - 1)))
        if set(keep) == set(selected):
            return ["这轮尚未减少景点。你可以告诉我想去掉哪一处，必去景点会保留。"]
        values["candidate_codes"], values["recommended_codes"] = keep, []
        values["seed_order"] = [code for code in values.get("seed_order", []) if code in keep]
        values["reservation_codes"] = [code for code in values.get("reservation_codes", []) if code in keep]
        if dates:
            dates["reservation_lines"] = [line for line in dates.get("reservation_lines", []) if line.split()[-1:] and line.split()[-1] in keep]
        return [f"已将本次候选从 {len(selected)} 处减少到 {len(keep)} 处，必去景点保留；生成后可查看实际安排。"]
    proposed = list(dict.fromkeys([*required, *selected, *(item[-1] for item in choices)]))
    values["recommended_codes"] = [code for code in proposed if code not in excluded][:max(limit, len(required))]
    return ["已根据现有资料补上推荐候选，预约情况会在下方标明。"] if values["recommended_codes"] else ["当前条件下没有找到合适的推荐候选，请调整预算或告诉我想去的景点。"]


def normalize_reservation_lines(lines):
    normalized = []
    for line in lines or ():
        if not isinstance(line, str):
            continue
        parts = [item for item in re.split(r"[\s|:：,，、/]+", line.strip()) if item]
        if len(parts) != 2:
            continue
        day_value, code = None, None
        for index, token in enumerate(parts):
            try:
                day_value = date.fromisoformat(token).isoformat()
                code = parts[1 - index]
                break
            except ValueError:
                continue
        if day_value and code:
            normalized.append(f"{day_value} {code}")
    return list(dict.fromkeys(normalized))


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
    return "已确认预约：" + "、".join(entries) + "。" if entries else ""


def multiday_status(state, places):
    dates = state["multiday"]
    values = chat_values(state["values"])
    lodging = dates.get("lodging_code")
    candidates = [code for code in values.get("candidate_codes", []) if code != lodging]
    reserved = list(multiday_bookings(dates, candidates))
    missing = list(dict.fromkeys([*missing_conditions({**values, "candidate_codes": candidates}), *pending_labels(state)]))
    if not dates["departure_date"]:
        missing = ["出发日期" if item == "出游日期" else item for item in missing]
        if "出发日期" not in missing:
            missing.insert(0, "出发日期")
    if not dates["return_date"]:
        missing.append("返程日期")
    elif dates["departure_date"] and dates["return_date"] <= dates["departure_date"]:
        missing.append("晚于出发日期的返程日期")
    if not lodging:
        missing.append("住宿附近的地点")
    pending, blocked = reservation_review(
        {**values, "candidate_codes": candidates, "recommended_codes": [], "reservation_codes": reserved}, places,
    )
    if lodging in values.get("must_visit_codes", []):
        missing.append("另一个住宿参考点")
    return list(dict.fromkeys(missing)), pending, blocked or bool(undated_reservations(dates, values, places))


def multiday_reply(state, catalog):
    dates = state["multiday"]
    places = catalog.get("attractions", [])
    missing, pending, blocked = multiday_status(state, places)
    labels = []
    for field, label in (("departure_date", "出发"), ("return_date", "返程")):
        if dates[field]:
            day = date.fromisoformat(dates[field])
            labels.append(f"{day.month}月{day.day}日{label}")
    replies = ["已记下" + "，".join(labels) + "。"] if labels else []
    if missing:
        replies.append("还需要" + "、".join(missing) + "。")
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
        if not blocked and not missing:
            replies.append("也可以先用其他景点生成路线。")
    elif not missing and not blocked:
        replies.append("安排整理好了，可以生成路线。")
    return "\n".join(replies)


def planning_reply(state, catalog):
    if state.get("multiday"):
        return multiday_reply(state, catalog)
    values = state["values"]
    missing = list(dict.fromkeys([*missing_conditions(chat_values(values)), *pending_labels(state)]))
    pending, blocked = reservation_review(values, catalog.get("attractions", []))
    if not missing and not any(pending.values()):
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
    if "出发地点" in missing:
        origin_names = ["五一广场附近" if place.code == "CS-START-PRESET-01" else place.name
                        for place in catalog.get("origins", [])]
        if len(origin_names) == 1:
            replies.append(f"请回复「从{origin_names[0]}出发」以确认起点。")
        elif origin_names:
            replies.append("请从这些起点中选一个：" + "、".join(origin_names) + "。")
    if "想去的景点" in missing:
        replies.append("景点也可以交给我推荐。")
    if pending["required"]:
        replies.append("、".join(pending["required"]) + "需预约，目前尚未确认。")
    if pending["unknown"]:
        replies.append("、".join(pending["unknown"]) + "的预约要求待核实。")
    if any(pending.values()):
        replies.append("如果已经预约，可以告诉我景点名称，也可以让我换成无需预约的景点。")
        if not blocked and not missing:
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
