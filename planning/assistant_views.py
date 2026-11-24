"""Itinerary assistant pages and the explicit confirmation boundary."""

import re
from types import SimpleNamespace
from datetime import date
from copy import deepcopy
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from catalog.models import CatalogState, Tag
from catalog.reservations import reservation_entry
from maps.panels import panel_context
from sharing.services import publishable_plan

from . import assistant_deepseek, assistant_drafts as drafts, assistant_plans as plans, assistant_tools as tools
from . import multiday_views, services, saved_places
from .assistant_state import merge_constraints
from .assistant_turn import (
    booking_cancellation,
    check_single_booking_date,
    read_only_draft_explanation,
    saved_required_all,
)
from .errors import CatalogUpdated, DomainError, InvalidInput
from .guided_views import _map_payload
from .models import Trip, TripStatus
from .presentation import route_cards, route_feedback
from .shortcuts import handle_domain_errors, hhmm_field


KEEP_ROUTE = re.compile(r"(?:请)?(?:撤销(?:刚才的|这次)?调整|取消(?:刚才的|这次)?调整|"
                        r"(?:还是)?(?:保留|按|照)(?:原(?:来)?(?:的)?|原先的)(?:路线|安排)(?:走)?|"
                        r"(?:还是)?(?:不调整|不改了|不跳过了|不要跳过))[。！!\s]*")


def _read_form(post, state, catalog, *, confirm=False):
    values = state["values"]
    if not state["show_conditions"]:
        return values
    submitted = {key: post.get(key, "") for key in tools.REQUIRED if key != "candidate_codes"}
    submitted.update({key: post.getlist(key) for key in
                      ("candidate_codes", "must_visit_codes", "interest_tags", "reservation_codes")})
    patch = tools.clean_fields(submitted, catalog)
    updated = {**values, **patch, "recommended_codes": []}
    updated["excluded_codes"] = [code for code in values.get("excluded_codes", []) if code not in updated["candidate_codes"]]
    booking_patch = {}
    if post.get("reservation_date") == updated["trip_date"]:
        booking_patch["reservation_codes"] = [code for code in patch["reservation_codes"] if code in updated["candidate_codes"]]
        booking_patch["_cancel_reservation_codes"] = [code for code in values.get("reservation_codes", [])
                                                     if code not in booking_patch["reservation_codes"]]
    merge_constraints(state, {**state, "values": updated}, catalog, booking_patch)
    slots = [(start, end) for start, end in zip(post.getlist("rest_start"), post.getlist("rest_end"))
             if start or end]
    old_slots = [(tools.clock(start), tools.clock(end)) for start, end, _ in values.get("rest_intervals", [])]
    if not confirm:
        updated["rest_slots"] = slots
        return updated
    rests = []
    for index, (start, end) in enumerate(slots):
        if not (start or end):
            continue
        before = values.get("rest_intervals", [])
        label = before[index][2] if index < len(before) and slots[index] == old_slots[index] else "固定休息"
        rests.append([hhmm_field({"time": start}, "time", "休息开始时间"),
                      hhmm_field({"time": end}, "time", "休息结束时间"), label])
    updated["rest_intervals"] = rests
    if not rests:
        updated["rest_node_codes"] = []
    updated.pop("rest_slots", None)
    return updated


def _trip_matches(user, arguments):
    query = arguments.get("query", "")
    if not isinstance(query, str) or len(query) > 80:
        raise InvalidInput("请确认要查找的行程名称。")
    trips = Trip.objects.filter(owner=user).select_related("adopted_plan", "current_condition")
    if query.strip():
        trips = trips.filter(Q(name__icontains=query.strip()) | Q(trip_date__icontains=query.strip()))
    return trips.order_by("-trip_date", "-pk")[:8]


def _adjust_context(request, trip, arguments):
    from execution.views import _context

    if not trip or trip.status != TripStatus.IN_PROGRESS:
        raise InvalidInput("请先打开正在进行的行程，再调整剩余路线。")
    context = _context(request, trip)
    position = arguments.get("location_code", "")
    if not isinstance(position, str) or (position and position not in {
        place.code for place in context["position_choices"]
    }):
        raise InvalidInput("请选择目前所在的景点或出发地点。")
    values = {"location_code": position}
    for field, label in (("adjust_time", "当前时间"), ("adjust_leave", "预计离开时间")):
        value = arguments.get(field)
        if value:
            values[field] = tools.clock(hhmm_field(arguments, field, label))
    optional = {stop["code"] for stop in context["route_stops"] if not stop["must"]}
    requested = arguments.get("skip_codes", [])
    if isinstance(requested, list) and all(isinstance(code, str) for code in requested):
        completed = [visit.place.name for visit in context["visits"]
                     if visit.place.code in requested and visit.result == "completed"]
        if completed:
            raise InvalidInput("已完成的景点不能再跳过：" + "、".join(completed) + "。请核对剩余景点或返程安排。")
    context.update(form_values=values, skip_codes=tools._choice_list(
        arguments.get("skip_codes", []), optional & set(context["remaining_order"]), "要跳过的景点"
    ))
    return context


def _prepare_batch(calls):
    queries, changes, invalid_queries, invalid_changes = [], [], [], []
    for call in calls:
        if not isinstance(call, dict):
            invalid_queries.append(call)
            continue
        name = call.get("tool")
        args = assistant_deepseek.normalize_tool_arguments(name, call.get("arguments"))
        valid = assistant_deepseek.valid_tool_arguments(args, name, allow_internal=True)
        normalized = {"tool": name, "arguments": args}
        if name in assistant_deepseek.READ_ONLY_TOOLS:
            (queries if valid else invalid_queries).append(normalized)
        else:
            (changes if valid else invalid_changes).append(normalized)
    return queries, changes, invalid_queries, invalid_changes


def _dispatch(request, trip, state, catalog, tool, arguments, context):
    for notice in arguments.get("_notices", []):
        if notice not in context.setdefault("turn_notices", []):
            context["turn_notices"].append(notice)
    if tool == "batch":
        calls = arguments.get("calls")
        if not isinstance(calls, list):
            raise InvalidInput("这次回复没能处理好，已有安排已保留，请再发一次。")
        queries, changes, invalid_queries, invalid_changes = _prepare_batch(calls)
        if invalid_queries or (invalid_changes and not queries):
            raise InvalidInput("这次回复没能处理好，已有安排已保留，请再发一次。")
        for call in queries:
            try:
                _dispatch(request, trip, state, catalog, call["tool"], call["arguments"], context)
            except InvalidInput as exc:
                context.setdefault("turn_notices", []).append(exc.message)
        if invalid_changes:
            labels = assistant_deepseek.unsaved_change_labels(changes + invalid_changes)
            notice = (f"部分工具参数无法核验，本轮以下修改未保存：{'、'.join(labels)}。"
                      if labels else "部分工具参数无法核验，本轮修改未保存。")
            if notice not in context.setdefault("turn_notices", []):
                context["turn_notices"].append(notice)
            return
        if not changes:
            return
        changed_state = deepcopy(state)
        changed_context = {**context, "turn_notices": list(context.get("turn_notices", []))}
        try:
            for call in changes:
                _dispatch(request, trip, changed_state, catalog, call["tool"], call["arguments"], changed_context)
        except InvalidInput as exc:
            if not queries:
                raise
            labels = assistant_deepseek.unsaved_change_labels(changes)
            prefix = f"本轮以下修改未保存（{'、'.join(labels)}）：" if labels else "本轮修改未保存。"
            context.setdefault("turn_notices", []).append(f"{prefix}{exc.message}")
        else:
            state.update(changed_state)
            for key in state.keys() - changed_state.keys():
                del state[key]
            context.update(changed_context)
            if any(call["tool"] in ("plan_trip", "revise_trip", "explain_multiday_request", "use_saved_places") for call in changes):
                context["batch_reply"] = tools.planning_reply(state, catalog)
        return
    arguments = assistant_deepseek.normalize_tool_arguments(tool, arguments)
    if not assistant_deepseek.valid_tool_arguments(arguments, tool, allow_internal=True):
        if (tool == "find_places" and isinstance(arguments, dict)
                and "query" in arguments and arguments.get("query") == ""
                and set(arguments) - assistant_deepseek.INTERNAL_ARGUMENT_KEYS <= {"query", "trip_date"}):
            raise InvalidInput("请告诉助手你想查哪个景点。")
        raise InvalidInput("这次回复没能处理好，已有安排已保留，请再发一次。")
    if tool in ("chat", "plan_trip", "revise_trip", "explain_multiday_request"):
        if arguments.get("trip_mode") == "single":
            tool = "revise_trip" if trip else "plan_trip"
            arguments = {**arguments, "trip_date": arguments.get("trip_date") or
                         arguments.get("departure_date") or state["values"].get("trip_date", "")}
        elif tool in ("plan_trip", "revise_trip") and (
            (state.get("multiday") and not arguments.get("trip_date")) or arguments.get("trip_mode") == "multiday" or
            arguments.get("lodging_code") or arguments.get("return_date")
        ):
            tool = "explain_multiday_request"
    before = {"values": state["values"], "multiday": state.get("multiday")}
    applied = {}
    if tool == "chat":
        reply = arguments.get("reply", "")
        if not isinstance(reply, str) or not reply.strip():
            raise InvalidInput("这次回复为空，请再发一次。")
        updates = {key: value for key, value in arguments.items() if key not in ("reply", "_notices")}
        if updates:
            if state.get("multiday") or any(updates.get(key) for key in ("departure_date", "return_date", "lodging_code")):
                _dispatch(request, trip, state, catalog, "explain_multiday_request", updates, context)
            else:
                _dispatch(request, trip, state, catalog, "plan_trip", updates, context)
        context["chat_reply"] = reply.strip()
    elif tool == "explain_multiday_request":
        if trip:
            for field in ("trip_date", "departure_date", "return_date"):
                if arguments.get(field):
                    services.validate_condition_date(trip, arguments[field])
            raise InvalidInput("请从「我的行程」的「开始规划」创建新的跨日行程。")
        old = state.get("multiday", {})
        locations = {place.code for key in ("origins", "attractions") for place in catalog.get(key, [])}
        uncertain = tools.uncertain_fields(arguments.get("uncertain_fields", []))
        departure = arguments.get("departure_date", arguments.get("trip_date", old.get("departure_date") or state["values"].get("trip_date")))
        if "trip_date" in uncertain or "departure_date" in uncertain:
            departure = old.get("departure_date") or state["values"].get("trip_date")
        dates = tools.multiday_dates({
            "departure_date": departure,
            "return_date": old.get("return_date") if "return_date" in uncertain else
                           arguments.get("return_date", old.get("return_date")),
        })
        if (departure and dates["return_date"] and departure < dates["return_date"]
                and arguments.get("departure_date") == dates["return_date"]):
            # An accepted departure was retained after the model copied the return date into both fields.
            uncertain = [key for key in uncertain if key not in ("trip_date", "departure_date")]
            arguments = {**arguments, "uncertain_fields": uncertain}
        lodging = old.get("lodging_code") if "lodging_code" in uncertain else arguments.get("lodging_code", old.get("lodging_code"))
        if lodging in locations:
            dates["lodging_code"] = lodging
            if "lodging_code" in arguments and "lodging_code" not in uncertain:
                applied["lodging_code"] = lodging
        elif "lodging_code" in arguments and "lodging_code" not in uncertain:
            raise InvalidInput("请选择住宿附近的规划起落点。")
        daily = {"daily_depart": "depart", "daily_deadline": "deadline"}
        cleaned = tools.clean_fields({field: arguments[key] for key, field in daily.items()
                                      if key in arguments and key not in uncertain}, catalog)
        for key, field in daily.items():
            value = cleaned.get(field, old.get(key))
            if value:
                dates[key] = value
            if field in cleaned and value:
                applied[key] = value
        for key in ("departure_date", "return_date"):
            if dates[key] and key not in uncertain and (key in arguments or key == "departure_date" and "trip_date" in arguments):
                applied[key] = dates[key]
        common_arguments = {
            **arguments, "trip_date": dates["departure_date"],
            "uncertain_fields": [key for key in uncertain if key not in ("lodging_code", "trip_date")],
        }
        state["values"], patch = tools.plan_suggestion(common_arguments, state["values"], catalog)
        applied.update({key: value for key, value in patch.items() if key != "trip_date"})
        state.update(multiday=dates, show_conditions=True, assisted=True)
        state.pop("pending", None)

    elif tool == "use_saved_places":
        if trip:
            plans.check_editable(trip, state["revision"])
        explicit_required = arguments.get("require_all") == "yes" and saved_required_all(request.POST.get("message", ""))
        context.setdefault("turn_notices", []).extend(saved_places.use_saved_places(
            owner=request.user, state=state, catalog=catalog, mode=arguments.get("mode", "append"),
            require_all=explicit_required))
    elif tool == "find_places":
        rows = tools.find_places(arguments)
        context["place_results"] = [*context.get("place_results", []), *rows]
        context["query_empty"] = "" if context["place_results"] else "没有找到这个景点。"
    elif tool == "find_trips":
        rows = list(_trip_matches(request.user, arguments))
        context.update(trip_results=rows, query_empty="" if rows else "没有找到匹配的行程。")
    elif tool == "adjust_remaining":
        if not trip:
            context["trip_results"] = list(
                Trip.objects.filter(owner=request.user, status=TripStatus.IN_PROGRESS)[:8]
            )
            context["query_empty"] = "" if context["trip_results"] else "你目前没有正在进行的行程。"
        else:
            adjustment = {**state.get("adjust", {}), **{
                key: arguments[key] for key in ("location_code", "adjust_time", "adjust_leave", "skip_codes")
                if key in arguments
            }}
            context["adjustment"] = _adjust_context(request, trip, adjustment)
            state["adjust"] = adjustment
    elif tool == "open_publish_preview":
        if not trip:
            rows = list(_trip_matches(request.user, {}))
            context.update(trip_results=rows, query_empty="" if rows else "请先生成并采用一条路线。")
            return
        if trip.multiday_id:
            context["query_empty"] = "跨日行程暂不支持公开分享。"
            return
        try:
            plan = publishable_plan(trip)
        except InvalidInput:
            if trip.current_condition_id:
                context["next_url"] = reverse("planning:guided_result", args=[trip.pk])
                context["next_label"] = "查看并采用路线"
            else:
                context["query_empty"] = "请先生成并采用一条路线。"
            return
        context["next_url"] = reverse("sharing:publish_preview", args=[trip.pk]) + f"?plan_id={plan.pk}"
        context["next_label"] = "打开发布预览"
    elif tool in ("plan_trip", "revise_trip"):
        if trip:
            plans.check_editable(trip, state["revision"])
        old_values = state["values"]
        updated, applied = tools.plan_suggestion(arguments, old_values, catalog)
        if trip:
            services.validate_condition_date(trip, updated.get("trip_date"))
        uncertain = tools.uncertain_fields(arguments.get("uncertain_fields", []))
        if "trip_date" in uncertain and old_values.get("trip_date"):
            state["date_before_clarification"] = old_values["trip_date"]
        elif updated.get("trip_date"):
            state.pop("date_before_clarification", None)
            if arguments.get("trip_date"):
                state.pop("multiday", None)
        if arguments.get("trip_mode") == "single":
            state.pop("multiday", None)
        state["suggested"] = [key for key in tools.PLAN_FIELDS if updated.get(key) and (
            old_values.get(key) != updated.get(key) or key in state.get("suggested", [])
        )]
        state["values"] = updated
        state.update(show_conditions=True, assisted=True)
        state.pop("pending", None)

    if tool in ("plan_trip", "revise_trip", "explain_multiday_request"):
        notices = context.setdefault("turn_notices", [])
        notices.extend(tools.apply_recommendations(state, catalog, arguments.get("recommendation_action")))
        for field in ("reservation_lines", "undated_reservation_codes", "_cancel_reservation_codes"):
            if field in arguments and field not in uncertain and not (field == "undated_reservation_codes" and "reservation_lines" in uncertain):
                applied[field] = arguments[field]
        if arguments.get("_invalid_booking_date"):
            applied.pop("reservation_lines", None)
        for notice in merge_constraints(before, state, catalog, applied):
            if notice not in notices:
                notices.append(notice)
        settled = {key for key, value in applied.items() if value or isinstance(value, list) or key == "budget_yuan"}
        if applied.get("_cancel_reservation_codes") and not state.get("multiday", {}).get("undated_reservation_codes"):
            settled.update(("reservation_codes", "reservation_lines"))
        tools.remember_uncertainty(state, {**arguments, **({"trip_mode": "single"} if not state.get("multiday") else {})}, settled)


def _display_conditions(context, state, catalog):
    values = state["values"]
    chat_missing = [*tools.missing_conditions(tools.chat_values(values)), *tools.pending_labels(state)]
    places = catalog.get("attractions", [])
    _, reservation_blocked = tools.reservation_review(values, places)
    dates = state.get("multiday")
    assisted = state.get("assisted", False) or bool(dates or state.get("search_retry"))
    if dates:
        chat_missing, _, reservation_blocked = tools.multiday_status(state, places)
        if not context.get("multiday_form"):
            context["multiday_form"] = multiday_views.MultiDayForm(
                catalog=catalog, initial={**multiday_views.assistant_initial(state, catalog),
                                          "request_key": state["request_keys"]["generate"]},
            )
    context.update(
        values=values, request_keys=state["request_keys"], show_conditions=state["show_conditions"],
        missing=list(dict.fromkeys([*tools.missing_conditions(values), *tools.pending_labels(state)])),
        missing_keys=[key for key in tools.REQUIRED if not values.get(key) or key in state.get("uncertain_fields", [])],
        suggested=state.get("suggested", []), assisted=assisted,
        chat_turns=state.get("chat_turns", []),
        multiday=dates,
        can_generate=assisted and not chat_missing and not reservation_blocked,
        retry_search=bool(state.get("search_retry")),
        origins=catalog.get("origins", []), tags=Tag.objects.filter(is_active=True),
        rest_slots=values.get("rest_slots", [
            (tools.clock(start), tools.clock(end)) for start, end, _ in values.get("rest_intervals", [])
        ]) + [("", "")],
    )
    context["places"] = places
    context["recommendations"] = [p.name for p in places if p.code in values.get("recommended_codes", [])]
    if assisted and context["editable"]:
        context["plan_card"] = _plan_card(values, catalog, places, dates)
        context["plan_reply"] = tools.planning_reply(state, catalog)
        if context["chat_turns"]:
            last = context["chat_turns"][-1]
            if not last.get("explanation") and (
                last.get("tool") in ("plan_trip", "revise_trip", "explain_multiday_request", "use_saved_places")
                or (last.get("tool") == "batch" and last.get("plan_reply"))
                or (not last.get("tool") and any(marker in last["reply"] for marker in ("还需要", "条件齐了")))
            ):
                reply = "\n".join(value for value in (last.get("changes"), *last.get("notices", []), context["plan_reply"], last.get("query_reply")) if value)
                context["chat_turns"] = [*context["chat_turns"][:-1], {**last, "reply": reply}]


def _plan_card(values, catalog, places, dates=None):
    origin_names = {p.code: p.name for p in catalog.get("origins", [])}
    origin_names["CS-START-PRESET-01"] = "五一广场附近"
    depart, deadline = (values.get(key, "") for key in ("depart", "deadline"))
    depart = depart.removesuffix(":00") if len(depart) == 8 else depart
    deadline = deadline.removesuffix(":00") if len(deadline) == 8 else deadline
    facts = [
        ("出游日期", values.get("trip_date")),
        ("出发地点", origin_names.get(values.get("origin_code"))),
    ]
    if dates:
        effective, _ = tools.effective_multiday(dates)
        facts[0] = ("出游日期", f"{dates['departure_date'] or '待确认'} 至 {dates['return_date'] or '待确认'}")
        lodging_names = {**{place.code: place.name for place in places}, **origin_names}
        facts.extend([
            ("住宿附近", lodging_names.get(dates.get("lodging_code"))),
            ("首日出发", depart), ("返程日最晚返回", deadline),
            ("住宿地每日时间", f"{effective['daily_depart'][:5]}–{effective['daily_deadline'][:5]}"),
        ])
    elif depart and deadline:
        facts.append(("出发至最晚返回", f"{depart}–{deadline}"))
    else:
        facts.extend([("出发时间", depart), ("最晚返回", deadline)])
    budget = values.get("budget_yuan")
    if budget:
        facts.append(("全程单人门票预算" if dates else "单人门票预算", budget + " 元"))
    facts = [(label, value) for label, value in facts if value]
    by_code = {p.code: p for p in places}
    rows = []
    candidates = tools.chat_values(values).get("candidate_codes", [])
    bookings = tools.multiday_bookings(dates, candidates) if dates else {}
    undated = {place.code for place in tools.undated_reservations(dates, values, places)} if dates else set()
    for code in candidates:
        place = by_code.get(code)
        if place and (not dates or code != dates.get("lodging_code")):
            rows.append({
                "place": place,
                "recommended": code in values.get("recommended_codes", []),
                "must": code in values.get("must_visit_codes", []),
                "reserved": code in bookings if dates else code in values.get("reservation_codes", []),
                "booked_dates": bookings.get(code),
                "booking_date_pending": code in undated,
                "reservation": tools.reservation_requirement(place.version),
                "reservation_entry": reservation_entry(place),
                "ticket": tools.catalog_ticket(place.version),
            })
    tags = list(values.get("interest_tags", []))
    if values.get("reservation_preference") == "not_required":
        tags.append("免预约")
    return {"facts": facts, "places": rows, "tags": tags,
            "all_recommended": bool(rows) and all(row["recommended"] for row in rows)} if facts or rows else None


def _query_reply(context):
    if context.get("place_results"):
        places = []
        for row in context["place_results"]:
            ticket = row.get("ticket")
            price = f"成人门票 {ticket / 100:.2f} 元" if ticket is not None else "门票待核实"
            applicable = f"（{row['day'].isoformat()}）" if row.get("day") else ""
            parts = [price]
            if row.get("hours"):
                parts.append(f"开放时间 {row['hours']}")
            if row.get("reservation"):
                parts.append(row["reservation"])
            places.append(row["place"].name + applicable + "：" + "，".join(parts))
        return "。".join(places) + "。"
    return context.get("query_empty", "")


def _chat_reply(tool, context, state, catalog):
    if context.get("draft_explanation"):
        return context["draft_explanation"]
    if tool == "batch" and (context.get("batch_reply") or context.get("chat_reply")):
        return "\n".join(
            value for value in (context.get("chat_reply"), context.get("batch_reply"), _query_reply(context)) if value
        )
    if tool == "chat":
        return context.get("chat_reply") or tools.planning_reply(state, catalog)
    if tool == "use_saved_places":
        return tools.planning_reply(state, catalog) if state.get("assisted") else ""
    if tool in ("plan_trip", "revise_trip", "explain_multiday_request"):
        return tools.planning_reply(state, catalog)
    if context.get("query_empty"):
        return context["query_empty"]
    if context.get("place_results"):
        return _query_reply(context)
    if context.get("trip_results"):
        return "找到" + str(len(context["trip_results"])) + "条行程。"
    if context.get("next_label"):
        return context["next_label"] + "。"
    return "我把调整内容带到了核对区。"


@login_required
@handle_domain_errors
@require_http_methods(["GET", "POST"])
def assistant(request, pk=None):
    trip = services.get_own_trip(request.user, pk) if pk else None
    try:
        return _assistant_page(request, trip, submit=request.method == "POST")
    except drafts.DraftConflict as exc:
        if trip:
            trip = services.get_own_trip(request.user, pk)
        return _assistant_page(request, trip, submit=False, error=exc.message)


def _assistant_page(request, trip, *, submit, error=None):
    draft = drafts.load(request, trip)
    state = deepcopy(draft.state)
    catalog = tools.catalog_for(trip)
    places = catalog.get("attractions", [])
    for place in places:
        place.version = place.latest_version()
    editable = not trip or trip.status == TripStatus.NOT_STARTED
    context = {"trip": trip, "editable": editable, "provider_available": tools.provider_available(),
               "manual_open": request.method == "GET" and request.GET.get("local") == "1", "error": error}
    if not submit and editable:
        if request.GET.get("local") == "1":
            state["show_conditions"] = True
        elif not trip and not any(state["values"].values()):
            state["show_conditions"] = False
    if submit:
        action = request.POST.get("action")
        message = request.POST.get("message", "").strip()
        if action == "use_saved":
            message = "按我收藏的景点安排。"
        context["message_text"] = message
        posted_key = request.POST.get("request_key")
        if action == "generate" and posted_key and posted_key == state.get("last_generation_key"):
            if state.get("result_multiday_id"):
                return redirect("planning:multiday_detail", pk=state["result_multiday_id"])
            return redirect("planning:guided_result", pk=state["result_trip_id"])
        if trip and action == "generate" and posted_key and posted_key == state.get("pending", {}).get("key"):
            return redirect("planning:assistant_preview", pk=trip.pk)
        drafts.validate(draft, request.POST, action)
        try:
            if action == "reset" and not trip:
                drafts.commit(draft, drafts.empty_state(None))
                return redirect("planning:assistant")
            if action == "generate" and tools.blocking_fields(state) and not any(
                key in request.POST for key in ("condition_form", "multiday_form")
            ):
                raise InvalidInput("请先确认" + "、".join(tools.pending_labels(state)) + "。")
            if action == "generate" and not trip and state.get("multiday"):
                manual = "multiday_form" in request.POST
                if not manual:
                    missing, _, blocked = tools.multiday_status(state, places)
                    if missing or blocked:
                        raise InvalidInput(tools.multiday_reply(state, catalog))
                data = request.POST if manual else {
                    **multiday_views.assistant_initial(state, catalog), "request_key": posted_key,
                }
                form = multiday_views.MultiDayForm(data, catalog=catalog)
                if manual:
                    context.update(multiday_form=form, manual_open=True)
                if not form.is_valid():
                    raise InvalidInput(" ".join(message for errors in form.errors.values() for message in errors))
                plan = multiday_views.generate_from_form(
                    user=request.user, form=form, values=state["values"],
                    on_saved=lambda plan: drafts.commit(draft, _generation_result(posted_key, result_multiday_id=plan.pk)),
                )
                return redirect("planning:multiday_detail", pk=plan.pk)
            values = state["values"]
            if editable and "condition_form" in request.POST:
                context["manual_open"] = action != "message"
                state["show_conditions"] = True
                values = _read_form(request.POST, state, catalog, confirm=action == "generate")
                if trip:
                    services.validate_condition_date(trip, values.get("trip_date"))
                state["suggested"] = [key for key in state.get("suggested", [])
                                      if values.get(key) == state["values"].get(key)]
                state["values"] = values
                if action == "generate":
                    state["uncertain_fields"] = []
                return_date = request.POST.get("return_date", "")
                context["manual_return_date"] = return_date
                if action == "generate" and not trip and return_date and return_date != values.get("trip_date"):
                    _dispatch(request, trip, state, catalog, "explain_multiday_request", {
                        "departure_date": values.get("trip_date"), "return_date": return_date,
                    }, context)
                    return _render(request, draft, trip, state, catalog, context, commit=True)
            if action in ("message", "use_saved"):
                if not 1 <= len(message) <= 1000:
                    raise InvalidInput("请输入 1 至 1000 字的需求。")
                confirmation = None
                if editable:
                    check_single_booking_date(message, state)
                    cancelled = booking_cancellation(message, state, places)
                    if cancelled is not None:
                        confirmation = ("plan_trip", {"_cancel_reservation_codes": cancelled})
                    else:
                        confirmation = tools.confirm_required_reservations(message, state, places)
                if action == "use_saved":
                    tool, arguments = "use_saved_places", {}
                elif trip and trip.status == TripStatus.IN_PROGRESS and KEEP_ROUTE.fullmatch(message):
                    state.pop("adjust", None)
                    tool, arguments = "chat", {"reply": "已取消这次调整，保留当前路线。"}
                elif confirmation is not None:
                    tool, arguments = confirmation
                else:
                    tool, arguments = tools.interpret(
                        user=request.user, trip=trip, message=message, values=values,
                        catalog=catalog, request_key=posted_key, recent_messages=state.get("recent_messages", []),
                        date_before_clarification=state.get("date_before_clarification", ""),
                        multiday=state.get("multiday"),
                        chat_turns=state.get("chat_turns", []),
                        pending_fields=tools.blocking_fields(state),
                    )
                pure_explanation = action == "message" and read_only_draft_explanation(message)
                if pure_explanation:
                    reply_text = (arguments.get("reply") if tool == "chat"
                                  and set(arguments) <= {"reply", "_notices"}
                                  and isinstance(arguments.get("reply"), str)
                                  and arguments["reply"].strip() else "已有安排保持原样。")
                    tool, arguments = "chat", {
                        "reply": reply_text,
                        **({"_notices": arguments["_notices"]} if arguments.get("_notices") else {}),
                    }
                before_values = dict(state["values"])
                before_dates = dict(state.get("multiday") or {})
                trial_state, trial_context = deepcopy(state), dict(context)
                _dispatch(request, trip, trial_state, catalog, tool, arguments, trial_context)
                receipt = tools.reservation_receipt(state, trial_state, places)
                if receipt:
                    trial_context.setdefault("turn_notices", []).append(receipt)
                state, context = trial_state, trial_context
                has_query_history = any(
                    turn.get("query_evidence") or turn.get("query_reply")
                    for turn in state.get("chat_turns", [])[-12:]
                )
                if editable and (state.get("assisted") or any(state["values"].values()) or state.get("multiday") or state.get("query_card") or state.get("query_results") or has_query_history) and (
                    (pure_explanation and (not trip or not trip.adopted_plan_id or arguments.get("reply") in ("已有安排保持原样。", "我按已经记录的出游条件说明安排。")))
                    or (not trip and state.get("assisted") and tools.wants_draft_explanation(message))
                ):
                    context["draft_explanation"] = tools.explain_draft(state, query_reply=_query_reply(context) or None)
                state["recent_messages"] = [*state.get("recent_messages", []), message][-2:]
                changes = tools.change_summary(before_values, state["values"], before_dates, state.get("multiday") or {})
                reply = "\n".join(value for value in (changes, *context.get("turn_notices", []), _chat_reply(tool, context, state, catalog)) if value)
                query_evidence = [
                    {
                        "code": row["place"].code,
                        "name": row["place"].name,
                        "day": row["day"].isoformat() if row.get("day") else None,
                        "hours": row.get("hours") or "待核实",
                        "ticket_cents": row.get("ticket"),
                        "reservation": row.get("reservation") or "待核实",
                    }
                    for row in context.get("place_results", [])
                ]
                turn_seq = state.get("turn_seq", 0) + 1
                state["turn_seq"] = turn_seq
                turn = {"id": turn_seq, "user": message, "reply": reply, "tool": tool, "changes": changes,
                        "notices": context.get("turn_notices", []), "query_reply": _query_reply(context),
                        **({"query_evidence": query_evidence} if query_evidence else {}),
                        **({"plan_reply": True} if tool == "batch" and context.get("batch_reply") and not context.get("chat_reply") else {}),
                        "explanation": bool(context.get("draft_explanation"))}
                context["latest_changes"] = changes
                state["chat_turns"] = [*state.get("chat_turns", []), turn][-12:]
                context["latest_reply_has_card"] = any(context.get(key) for key in
                                                       ("place_results", "trip_results", "next_url", "adjustment"))
                context["message_text"] = ""
            elif action == "recommend" and editable:
                suggested = values.get("recommended_codes", [])
                if tools.provider_available() and not suggested:
                    tool, arguments = tools.interpret(
                        user=request.user, trip=trip,
                        message="请按现有条件推荐候选景点。只给出 recommended_codes 和可选 seed_order。",
                        values=values, catalog=catalog, request_key=posted_key,
                        chat_turns=state.get("chat_turns", []),
                    )
                    if tool not in ("plan_trip", "revise_trip") or not arguments.get("recommended_codes"):
                        raise InvalidInput("这次没有合适的推荐，请选择想去的景点。")
                    recommendation = {key: arguments[key] for key in ("recommended_codes", "seed_order")
                                      if key in arguments}
                    _dispatch(request, trip, state, catalog, tool, recommendation, context)
                    return _render(request, draft, trip, state, catalog, context, commit=True)
                interests = set(values.get("interest_tags", []))
                preferred = [p.code for p in catalog.get("attractions", []) if interests.intersection(
                    tag.name for tag in p.tags.all()
                )]
                values["candidate_codes"] = list(dict.fromkeys([
                    *values.get("candidate_codes", []), *(suggested or preferred or [
                        p.code for p in catalog.get("attractions", [])
                    ]),
                ]))
                state["show_conditions"] = True
                state.pop("pending", None)
            elif action == "generate" and editable:
                if "condition_form" not in request.POST:
                    if not (state.get("assisted") or state.get("search_retry")):
                        raise InvalidInput("请先告诉我你的出游需求。")
                    values = tools.chat_values(values)
                    if tools.reservation_review(values, places)[1]:
                        raise InvalidInput("请先确认预约，或换成无需预约的景点。")
                state["show_conditions"] = True
                if trip:
                    state.pop("pending", None)
                    state["pending"] = plans.stage_preview(
                        trip=trip, values=values, key=posted_key, assisted=state.get("assisted", False),
                        revision=state["revision"],
                    )
                    drafts.commit(draft, state)
                    return redirect("planning:assistant_preview", pk=trip.pk)
                assisted = state.get("assisted", False)
                with transaction.atomic():
                    saved = plans.bind_new_trip(user=request.user, values=values, key=posted_key,
                                                retry=state.get("search_retry"))
                    state["search_retry"] = saved
                    drafts.commit(draft, state)
                search_error = plans.search_new_trip(user=request.user, values=values, key=posted_key,
                                                     assisted=assisted, saved=saved)
                if search_error:
                    version = draft.draft_version
                    draft.refresh_from_db()
                    if draft.draft_version != version:
                        raise drafts.DraftConflict()
                    context["error"] = search_error
                    return _render(request, draft, trip, draft.state, catalog, context)
                drafts.commit(draft, _generation_result(posted_key, result_trip_id=saved["trip_id"]))
                return redirect("planning:guided_result", pk=saved["trip_id"])
            else:
                raise InvalidInput("请选择当前行程可用的操作。")
        except tools.AssistantUnavailable:
            if editable:
                context["error"] = ("助手暂不可用，已有条件已保留。可稍后重试；"
                                    "若「出游安排」已齐备可直接点击「确认并生成路线」，或返回查看行程。")
            else:
                context["error"] = "助手暂不可用。可以返回行程页面继续调整或登记进度。"
            state["show_conditions"] = editable
        except drafts.DraftConflict:
            raise
        except DomainError as exc:
            context["error"] = exc.message
    return _render(request, draft, trip, state, catalog, context, commit=submit)


def _generation_result(key, **result):
    return {**drafts.empty_state(None), "last_generation_key": key, **result}


def _render(request, draft, trip, state, catalog, context, *, commit=False):
    if trip and "adjust" in state and "adjustment" not in context and trip.status == TripStatus.IN_PROGRESS:
        context["adjustment"] = _adjust_context(request, trip, state["adjust"])
    turn_id = state["chat_turns"][-1].get("id") if state.get("chat_turns") else None
    if context.get("error"):
        state.pop("query_card", None)
        state.pop("query_results", None)
        context.pop("place_results", None)
    elif "place_results" in context:
        state["query_card"] = {
            "turn": turn_id,
            "rows": [{
                "place": {"code": row["place"].code, "name": row["place"].name},
                **{key: row.get(key) for key in ("ticket", "hours", "reservation", "reservation_entry")},
                **{key: row[key].isoformat() if row.get(key) else None for key in ("day", "source_date")},
            } for row in context["place_results"]],
        }
        state.pop("query_results", None)
    elif commit:
        state.pop("query_card", None)
        state.pop("query_results", None)
    else:
        card = state.get("query_card")
        if card and card.get("turn") == turn_id and card.get("rows"):
            context["place_results"] = [{
                **row, **{key: date.fromisoformat(row[key]) if row.get(key) else None for key in ("day", "source_date")},
            } for row in card["rows"]]
    if trip and trip.status == TripStatus.IN_PROGRESS:
        facts = tools.execution_context(trip)
        context["execution_summary"] = f"已完成 {len(facts['completed_codes'])} 处景点，尚未访问 {len(facts['remaining_order'])} 处。"
        if facts["reported_location_code"]:
            name = next((place["name"] for place in facts["position_choices"]
                         if place["code"] == facts["reported_location_code"]), facts["reported_location_code"])
            context["execution_summary"] += f"上次确认的位置：{name}。"
        context["execution_summary"] += "可以告诉我要调整哪处景点或返程安排。"
    if commit:
        drafts.commit(draft, state)
        state = draft.state
    _display_conditions(context, state, catalog)
    context["draft_version"] = draft.draft_version
    return render(request, "planning/assistant.html", context)


def _pending(request, trip):
    return drafts.load(request, trip).state.get("pending")


@login_required
@handle_domain_errors
@require_http_methods(["GET", "POST"])
def staged_result(request, pk):
    trip = services.get_own_trip(request.user, pk)
    pending = _pending(request, trip)
    if request.method == "POST":
        key = request.POST.get("preview_key", "")
        if len(key) != 32:
            raise InvalidInput("这份预览已失效，请重新生成。")
        plans.adopt_stage(user=request.user, trip=trip, key=key, pending=pending)
        return redirect("planning:guided_result", pk=pk)
    if not pending:
        return redirect("planning:assistant_trip", pk=pk)
    plans.check_editable(trip, pending["revision"])
    if pending["catalog_revision"] != CatalogState.current():
        raise CatalogUpdated("景点资料已更新，请返回助手重新生成。")
    preview = plans.preview_from_stage(trip, pending)
    condition = preview.condition_version
    previous = trip.adopted_plan
    names = services.place_name_map()
    omitted, conflicts = route_feedback(condition, preview.result_snapshot, preview.order,
                                        SimpleNamespace(input_snapshot=pending["feedback"]), names)
    context = {
        "trip": trip, "condition": condition, "is_route_preview": True, "staged_key": pending["key"],
        "display_day": condition.trip_date, "latest_result": preview.result_snapshot,
        "route_stop_count": len(preview.order), "omitted_places": omitted, "planning_conflicts": conflicts,
        "route_rows": route_cards(trip, preview),
        "origin_label": "五一广场附近" if condition.origin.code == "CS-START-PRESET-01" else condition.origin.name,
    }
    if previous:
        context["previous_result"] = previous.result_snapshot
        context["previous_names"] = [names.get(code, code) for code in previous.order]
        context["proposed_names"] = [names.get(code, code) for code in preview.order]
    if preview.order:
        data_url = reverse("planning:assistant_map", args=[pk]) + f"?preview={pending['key']}"
        context.update(panel_context(payload=_map_payload(trip, preview.order, plan=preview), data_url=data_url))
    return render(request, "planning/guided_result.html", context)


@login_required
@handle_domain_errors
@require_http_methods(["GET"])
def staged_map(request, pk):
    trip = services.get_own_trip(request.user, pk)
    pending = _pending(request, trip)
    if (not pending or request.GET.get("preview") != pending["key"]
            or pending["catalog_revision"] != CatalogState.current()):
        raise InvalidInput("这份预览已失效，请重新生成。")
    plans.check_editable(trip, pending["revision"])
    preview = plans.preview_from_stage(trip, pending)
    return JsonResponse({"ok": True, "payload": _map_payload(trip, preview.order, plan=preview)})
