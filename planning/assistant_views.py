"""行程助手页面视图与显式确认边界。"""

from types import SimpleNamespace
from datetime import date, timedelta
from copy import deepcopy
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import json
import re
from uuid import uuid4

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.sessions.models import Session
from django.core import signing
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from catalog.models import CatalogState
from catalog.reservations import reservation_entry
from maps.panels import panel_context
from sharing.services import publishable_plan

from . import assistant_plans as plans, assistant_tools as tools, multiday_views, services, saved_places
from .assistant_turn import guard_child_dates, saved_required_all
from .errors import CatalogUpdated, DomainError, InvalidInput
from .guided_views import _map_payload
from .models import Trip, TripStatus
from .presentation import route_cards, route_feedback
from .shortcuts import handle_domain_errors, hhmm_field


def _session_key(trip):
    return f"itinerary_assistant_{trip.pk if trip else 'new'}"


def _wants_json(request):
    return (request.headers.get("X-Requested-With") == "XMLHttpRequest"
            or "application/json" in request.headers.get("Accept", ""))


def _replay_response(request, trip, url):
    if not _wants_json(request):
        return redirect(url)
    entry = reverse("planning:assistant_trip", args=[trip.pk]) if trip else reverse("planning:assistant")
    if url != entry:
        response = JsonResponse({"ok": True, "redirect_url": url})
        response["Cache-Control"] = "no-store"
        return response
    return _json_snapshot(request, trip)


def _json_snapshot(request, trip, *, error="", show_fallback_links=False):
    _refresh_session(request)
    state = _state(request, trip)
    catalog = tools.catalog_for(trip)
    for place in catalog.get("attractions", []):
        place.version = place.latest_version()
    action = request.POST.get("action")
    chat = action in ("message", "use_saved")
    message_text = None
    if error and (chat or "message" in request.POST):
        message_text = ("按我收藏的景点安排。" if action == "use_saved"
                        else request.POST.get("message", "").strip())[:1000]
    elif not error and chat:
        message_text = ""
    context = _render_context(request, trip, state, catalog, {
        "trip": trip, "editable": not trip or trip.status == TripStatus.NOT_STARTED,
        "provider_available": tools.provider_available(), "error": error,
        "message_text": message_text, "show_fallback_links": show_fallback_links,
    })
    response = JsonResponse({
        "ok": not bool(error), "draft_version": context["draft_version"],
        "request_key": context["form_key"], "has_plan_card": bool(context.get("plan_card")),
        "can_generate": context["can_generate"], "has_adjustment": bool(context.get("adjustment")),
        "has_place_results": bool(context.get("place_results")),
        "has_trip_results": bool(context.get("trip_results")),
        "error": error, "message_text": message_text, "show_fallback_links": show_fallback_links,
        **{field + "_html": (render_to_string(f"planning/_assistant_{field}.html", context, request=request)
                             if field != "plan_card" or context.get("plan_card") else "")
           for field in ("transcript", "plan_card", "heading_actions")},
        "composer_placeholder": context["composer_placeholder"],
    })
    response["Cache-Control"] = "no-store"
    return response


def _state(request, trip):
    state = deepcopy(request.session.get(_session_key(trip)))
    previous = state if isinstance(state, dict) else {}
    revision = trip.revision if trip else None
    new_session = not isinstance(state, dict) or state.get("revision") != revision
    if new_session:
        state = {
            "values": tools.trip_values(trip), "revision": revision, "key": uuid4().hex,
        }
        state["version"] = tools.draft_state(previous).version + (1 if previous else 0)
        state["receipts"] = previous.get("receipts", [])
    state.setdefault("revision", revision)
    tools.project_draft(state, tools.draft_state(state))
    state["key"] = uuid4().hex
    return state


def _refresh_session(request):
    """在中间件写回前丢弃本次请求的 Session 快照（含异常路径）。"""
    row = Session.objects.filter(session_key=request.session.session_key).first()
    request.session._session_cache = row.get_decoded() if row else {}
    request.session.modified = False


def _payload_hash(post):
    payload = {key: post.getlist(key) for key in sorted(post)
               if key not in ("csrfmiddlewaretoken", "request_key", "draft_version", "action")}
    payload["action"] = post.get("action")
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _replay(state, key, payload_hash):
    receipt = next((item for item in state.get("receipts", []) if item["key"] == key), None)
    if receipt and receipt["payload_hash"] != payload_hash:
        raise InvalidInput("请求标识已用于不同内容，请核对后重新提交。")
    return receipt


class _ReceiptReplay(Exception):
    def __init__(self, url):
        self.url = url


@contextmanager
def _commit(request, trip, state, version, key, payload_hash):
    """对比持久化版本号后单次落盘，避免中间件覆盖陈旧快照。

    模型调用与路线搜索均在事务边界之前完成，此处仅持久化已就绪结果。
    """
    try:
        with transaction.atomic():
            row = Session.objects.select_for_update().get(session_key=request.session.session_key)
            data = row.get_decoded()
            latest = data.get(_session_key(trip), {})
            replay = _replay(latest, key, payload_hash)
            if replay:
                raise _ReceiptReplay(replay["url"])
            latest_version = tools.draft_state(latest).version
            if latest and trip and latest.get("revision") != trip.revision:
                latest_version += 1
            if latest_version != version:
                raise InvalidInput("页面已更新，草稿版本冲突，请核对最新条件后再提交。")
            receipt = {"key": key, "payload_hash": payload_hash}
            yield receipt
            tools.project_draft(state, replace(tools.draft_state(state), version=version + 1))
            state["version"] = version + 1
            state["receipts"] = [*latest.get("receipts", []), receipt][-20:]
            data[_session_key(trip)] = state
            # 版本号比对同时为 SQLite 提供乐观锁保护。
            updated = Session.objects.filter(pk=row.pk, session_data=row.session_data).update(
                session_data=request.session.encode(data))
            if not updated:
                raise InvalidInput("页面已更新，草稿版本冲突，请核对最新条件后再提交。")
    finally:
        _refresh_session(request)


def _success(request, trip, state, context, version, key, payload_hash):
    if "place_results" in context:
        state["query_results"] = [{
            "place": {"code": row["place"].code, "name": row["place"].name},
            **{field: row.get(field) for field in ("ticket", "hours", "reservation", "reservation_entry")},
            **{field: row[field].isoformat() if row.get(field) else None for field in ("day", "source_date")},
        } for row in context["place_results"]]
    state["attachments"] = {field: context[field] for field in
                            ("next_url", "next_label", "query_empty", "latest_reply_has_card", "card_notice") if field in context}
    if "trip_results" in context:
        state["attachments"]["trip_ids"] = [item.pk for item in context["trip_results"]]
    url = reverse("planning:assistant_trip", args=[trip.pk]) if trip else reverse("planning:assistant")
    with _commit(request, trip, state, version, key, payload_hash) as receipt:
        receipt["url"] = url
    return _replay_response(request, trip, url)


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


def _dispatch(request, trip, state, catalog, tool, arguments, context):
    if tool == "batch":
        for call in arguments["calls"]:
            _dispatch(request, trip, state, catalog, call["tool"], call["arguments"], context)
        if any(call["tool"] in ("update_plan", "use_saved_places") for call in arguments["calls"]):
            context["batch_planning"] = True
        return
    _dispatch_tool(request, trip, state, catalog, tool, arguments, context)


def _dispatch_tool(request, trip, state, catalog, tool, arguments, context):
    reply = arguments.get("reply", "")
    planning_tool = tool in ("update_plan",)
    hard_conflict = bool(arguments.get("_notices"))
    if not planning_tool and isinstance(reply, str) and reply.strip():
        context.setdefault("model_replies", []).append(reply.strip())
    for notice in arguments.get("_notices", []):
        if notice not in context.setdefault("turn_notices", []):
            context["turn_notices"].append(notice)
    if tool == "chat":
        if not isinstance(reply, str) or not reply.strip():
            raise InvalidInput("这次回复为空，请再发一次。")
    elif tool == "update_plan":
        if trip:
            plans.check_editable(trip, state["revision"])
        if trip and trip.multiday_id:
            arguments = dict(arguments)
            uncertain = list(arguments.get("uncertain_fields", []))
            notices = guard_child_dates(arguments, uncertain, str(trip.trip_date))
            hard_conflict = hard_conflict or bool(notices)
            for notice in notices:
                if notice not in context.setdefault("turn_notices", []):
                    context["turn_notices"].append(notice)
            arguments.update(trip_date=str(trip.trip_date), uncertain_fields=uncertain)
        transition = tools.apply_planning_instruction(
            state, arguments, catalog, message=request.POST.get("message", ""))
        if trip and transition.state.trip_mode == "multiday":
            raise InvalidInput("请从「开始规划」创建新的跨日行程。")
        _draft_notices(transition, catalog, context)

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
            context["adjustment"] = _adjust_context(request, trip, arguments)
            state["adjust"] = {key: arguments[key] for key in
                               ("location_code", "adjust_time", "adjust_leave", "skip_codes") if key in arguments}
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
    if tool in ("update_plan",):
        if (planning_tool and not transition.rejected and not hard_conflict and not tools.blocking_fields(state)
                and isinstance(reply, str) and reply.strip()):
            context.setdefault("model_replies", []).append(reply.strip())
        action = arguments.get("recommendation_action")
        draft = tools.draft_state(state)
        if not action and draft.reservation_preference == "not_required" and not draft.candidate_codes:
            action = "recommend"
        context.setdefault("turn_notices", []).extend(tools.apply_recommendations(
            state, catalog, action))


def _draft_notices(transition, catalog, context):
    names = {place.code: place.name for place in catalog.get("attractions", [])}
    for issue in (*transition.removals, *transition.rejected):
        if issue.reason == "booking_conflict":
            context.setdefault("turn_notices", []).append(
                f"「{names.get(issue.code, issue.code)}」需要预约或预约规则待核实，本次免预约偏好未生效，其他修改已保留。")
        if issue.field == "reservations" and issue.code and issue.reason != "date_confirmed":
            message = issue.message.replace(issue.code, names.get(issue.code, issue.code), 1)
            if message not in context.setdefault("turn_notices", []):
                context["turn_notices"].append(message)


def _display_conditions(context, state, catalog):
    values = state["values"]
    draft = tools.draft_state(state)
    readiness = tools.draft_readiness(draft, catalog)
    places = catalog.get("attractions", [])
    dates = state.get("multiday")
    assisted = state.get("assisted", False) or bool(dates)
    missing, details = tools._readiness_labels(draft, readiness, places)
    keys = list(dict.fromkeys((*readiness.missing_fields, *(issue.field for issue in readiness.issues))))
    context.update(
        values=values, form_key=state["key"], draft_version=draft.version,
        missing=list(dict.fromkeys([*missing, *details, *(issue.message for issue in readiness.issues if issue.field == "reservations")])),
        missing_keys=["trip_date" if key == "departure_date" and draft.trip_mode == "single" else key for key in keys],
        assisted=assisted,
        chat_turns=state.get("chat_turns", []),
        multiday=dates,
        can_generate=assisted and readiness.ready,
    )
    if assisted and context["editable"]:
        context["plan_card"] = _plan_card(values, catalog, places, dates, state.get("uncertain_fields", []), draft=draft)
        if not context["chat_turns"]:
            context["plan_reply"] = tools.planning_reply(state, catalog, draft, readiness)


def _iso_day(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return None
    return day if 2000 <= day.year <= 2100 else None


def _reservation_dates(start, end, uncertain_fields):
    start, end = _iso_day(start), _iso_day(end)
    if (not start or not end or not 0 <= (end - start).days < 14
            or set(uncertain_fields) & {"departure_date", "trip_date", "return_date"}):
        return []
    return [(start + timedelta(days=offset)).isoformat() for offset in range((end - start).days + 1)]


def _plan_card(values, catalog, places, dates=None, uncertain_fields=(), *, draft=None):
    date_choices = _reservation_dates(dates.get("departure_date"), dates.get("return_date"), uncertain_fields) if dates else []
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
        pending_budget = "budget_yuan" in uncertain_fields or (draft is not None and (
            "budget_yuan" in draft.uncertain_fields or
            draft.pending_question is not None and draft.pending_question.slot == "budget_yuan"))
        facts.append(("全程单人门票预算" if dates else "单人门票预算",
                      budget + " 元" + ("（待确认）" if pending_budget else "")))
    facts = [(label, value) for label, value in facts if value]
    by_code = {p.code: p for p in places}
    rows = []
    candidates = tools.chat_values(values).get("candidate_codes", [])
    bookings = tools.multiday_bookings(dates, candidates) if dates else {}
    undated = {place.code for place in tools.undated_reservations(dates, values, places)} if dates else set()
    if not dates and draft is not None:
        undated = {booking.code for booking in draft.reservations if booking.day is None}
    for code in candidates:
        place = by_code.get(code)
        if place:
            reservation = tools.reservation_requirement(place.version)
            reserved = code in bookings if dates else code in values.get("reservation_codes", [])
            can_confirm = reservation == "required" and not reserved and (
                bool(date_choices) if dates else bool(values.get("trip_date")) and "trip_date" not in uncertain_fields)
            rows.append({
                "place": place,
                "recommended": code in values.get("recommended_codes", []),
                "must": code in values.get("must_visit_codes", []),
                "reserved": reserved,
                "can_confirm_reservation": can_confirm,
                "reservation_date_choices": date_choices if dates and can_confirm else [],
                "can_cancel_reservation": reserved or code in undated or bool(dates and code in dates.get("undated_reservation_codes", [])),
                "booked_dates": bookings.get(code),
                "booking_date_pending": code in undated,
                "reservation": reservation,
                "reservation_entry": reservation_entry(place),
                "ticket": tools.catalog_ticket(place.version),
            })
    tags = list(values.get("interest_tags", []))
    if values.get("reservation_preference") == "not_required":
        tags.append("免预约")
    excluded = draft.excluded_codes if draft is not None else values.get("excluded_codes", [])
    excluded_places = [by_code[code] for code in excluded if code in by_code]
    return {"facts": facts, "places": rows, "tags": tags, "excluded_places": excluded_places,
            "all_recommended": bool(rows) and all(row["recommended"] for row in rows)} if facts or rows or excluded_places else None


def _query_reply(context):
    if context.get("place_results"):
        places = []
        for row in context["place_results"]:
            ticket = row.get("ticket")
            price = f"成人门票 {ticket / 100:.2f} 元" if ticket is not None else "门票待核实"
            applicable = f"（{row['day'].isoformat()}）" if row.get("day") else ""
            places.append(row["place"].name + applicable + "：" + price)
        return "。".join(places) + "。"
    return context.get("query_empty", "")


def _require_ready(state, catalog):
    draft = tools.draft_state(state)
    readiness = tools.draft_readiness(draft, catalog)
    if not readiness.ready:
        raise InvalidInput(tools.planning_reply(state, catalog, draft, readiness))


def _chat_reply(tool, context, state, catalog):
    layers = [context.get("latest_changes", ""), *context.get("turn_notices", [])]
    if (tool in ("update_plan", "use_saved_places")
            or context.get("batch_planning") or context.get("chat_planning")):
        draft = tools.draft_state(state)
        layers.append(tools.planning_reply(state, catalog, draft, tools.draft_readiness(draft, catalog)))
    if context.get("next_label"):
        layers.append(context["next_label"] + "。")
    if context.get("draft_explanation"):
        layers.append(context["draft_explanation"])
    else:
        layers.append(_query_reply(context))
    if context.get("trip_results"):
        layers.append("找到" + str(len(context["trip_results"])) + "条行程。")
    if not context.get("draft_explanation"):
        layers.extend(context.get("model_replies", []))
    return "\n".join(dict.fromkeys(line for value in layers if value for line in value.splitlines() if line)) or "我把调整内容带到了核对区。"


@login_required
@handle_domain_errors
@require_http_methods(["GET", "POST"])
def assistant(request, pk=None):
    trip = services.get_own_trip(request.user, pk) if pk else None
    state = _state(request, trip)
    catalog = tools.catalog_for(trip)
    places = catalog.get("attractions", [])
    for place in places:
        place.version = place.latest_version()
    editable = not trip or trip.status == TripStatus.NOT_STARTED
    context = {"trip": trip, "editable": editable, "provider_available": tools.provider_available()}
    if request.method == "POST":
        action = request.POST.get("action")
        message = request.POST.get("message", "").strip()
        if action == "use_saved":
            message = "按我收藏的景点安排。"
        context["message_text"] = message
        posted_key = request.POST.get("request_key", "")
        try:
            _refresh_session(request)
            state = _state(request, trip)
            if not re.fullmatch(r"[0-9a-f]{32}", posted_key):
                raise InvalidInput("请求标识 request_key 缺失或无效，请重新提交。")
            raw_version = request.POST.get("draft_version", "")
            if not re.fullmatch(r"[0-9]{1,18}", raw_version):
                raise InvalidInput("草稿版本 draft_version 缺失或无效，请重新提交。")
            version = int(raw_version)
            payload_hash = _payload_hash(request.POST)
            replay = _replay(state, posted_key, payload_hash)
            if replay:
                return _replay_response(request, trip, replay["url"])
            if version != tools.draft_state(state).version:
                persisted = request.session.get(_session_key(trip))
                if trip and isinstance(persisted, dict) and persisted.get("revision") != trip.revision:
                    raise InvalidInput("行程已更新，草稿版本冲突，请核对最新条件后再提交。")
                raise InvalidInput("页面已更新，草稿版本冲突，请核对最新条件后再提交。")
            state.pop("query_results", None)
            state.get("attachments", {}).pop("trip_ids", None)
            if action == "close_adjust":
                if not (trip and trip.status == TripStatus.IN_PROGRESS) and "adjust" not in state:
                    raise InvalidInput("当前没有可收起的调整核对区。")
                state.pop("adjust", None)
                return _success(request, trip, state, context, version, posted_key, payload_hash)
            if action in ("condition_form", "recommend") or any(
                field in request.POST for field in ("condition_form", "multiday_form")
            ):
                raise InvalidInput("此提交入口已停用，请通过对话确认条件，或使用引导规划、跨日规划。")
            if action in ("card_remove_place", "card_restore_place", "card_toggle_must", "card_confirm_reservation", "card_cancel_reservation"):
                if not editable:
                    raise InvalidInput("当前行程不可编辑，请返回行程查看。")
                if trip:
                    plans.check_editable(trip, state["revision"])
                before = tools.draft_state(state)
                code = request.POST.get("place_code", "")
                place = next((place for place in places if place.code == code), None)
                eligible = before.excluded_codes if action == "card_restore_place" else before.candidate_codes
                if place is None or code not in eligible:
                    if action == "card_restore_place":
                        raise InvalidInput("请选择本次已排除的有效景点。")
                    raise InvalidInput("请选择当前候选清单中的有效景点。")
                if action == "card_restore_place":
                    transition = tools.transition_draft(before, restore=(code,))
                    notice = f"已恢复「{place.name}」到候选清单。"
                elif action == "card_remove_place":
                    transition = tools.transition_draft(before, exclude=(code,))
                    notice = f"已移除「{place.name}」，并记入本次排除。"
                elif action == "card_toggle_must":
                    transition = tools.transition_draft(before, toggle_must_visit=(code,))
                    notice = (f"已取消「{place.name}」的必去标记。" if code in before.must_visit_codes
                              else f"已将「{place.name}」设为必去。")
                elif action == "card_confirm_reservation":
                    if before.trip_mode == "multiday":
                        if not _reservation_dates(before.departure_date, before.return_date, before.uncertain_fields):
                            raise InvalidInput("先告诉我跨日出游日期，再确认预约。")
                    elif not before.departure_date or "departure_date" in before.uncertain_fields:
                        raise InvalidInput("先告诉我出游日期，再确认预约。")
                    requirement = tools.reservation_requirement(place.version)
                    if requirement != "required":
                        raise InvalidInput("该景点无需预约。" if requirement == "not_required" else "该景点的预约要求待核实。")
                    if any(item.code == code and item.day for item in before.reservations):
                        raise InvalidInput("该景点已经确认预约。")
                    reservation_date = before.departure_date
                    if before.trip_mode == "multiday":
                        reservation_date = request.POST.get("reservation_date", "").strip()
                        if not _iso_day(reservation_date):
                            raise InvalidInput("请选择有效的预约日期。")
                        if not before.departure_date <= reservation_date <= before.return_date:
                            raise InvalidInput(f"预约日期须在行程日期范围内（{before.departure_date} 至 {before.return_date}）。")
                    transition = tools.transition_draft(before, confirm_reservations=(tools.Reservation(code, reservation_date),))
                    notice = f"已确认「{place.name}」预约（{reservation_date}）。"
                else:
                    if not any(item.code == code for item in before.reservations):
                        raise InvalidInput("该景点尚无预约确认可取消。")
                    transition = tools.transition_draft(before, cancel_reservations=(code,))
                    notice = f"已取消「{place.name}」的预约确认。"
                tools.project_draft(state, transition.state)
                if action == "card_confirm_reservation":
                    notice = "\n".join((notice, *tools.draft_conflicts(transition.state, places)))
                state.pop("pending", None)
                if transition.changes:
                    context["card_notice"] = notice
                return _success(request, trip, state, context, version, posted_key, payload_hash)
            if action == "reset" and not trip:
                state = {"values": {}, "revision": None}
                with _commit(request, trip, state, version, posted_key, payload_hash) as receipt:
                    receipt["url"] = reverse("planning:assistant")
                return redirect("planning:assistant")
            if action == "generate" and not trip and state.get("multiday"):
                _require_ready(state, catalog)
                data = {**multiday_views.assistant_initial(state, catalog), "request_key": posted_key}
                form = multiday_views.MultiDayForm(data, catalog=catalog)
                if not form.is_valid():
                    raise InvalidInput("请核对" + "、".join(form.fields[key].label for key in form.errors if key in form.fields) + "。")
                @contextmanager
                def commit_plan(plan):
                    with _commit(request, trip, state, version, posted_key, payload_hash) as receipt:
                        yield
                        state.clear()
                        state.update(values={}, revision=None)
                        receipt["url"] = reverse("planning:multiday_detail", args=[plan.pk])

                plan = multiday_views.generate_from_form(
                    user=request.user, form=form, values=state["values"], commit=commit_plan)
                return redirect("planning:multiday_detail", pk=plan.pk)
            values = state["values"]
            if action in ("message", "use_saved"):
                if not 1 <= len(message) <= 1000:
                    raise InvalidInput("请输入 1 至 1000 字的需求。")
                if action == "use_saved":
                    tool, arguments = "use_saved_places", {}
                else:
                    tool, arguments = tools.interpret(
                        user=request.user, trip=trip, message=message, values=values,
                        catalog=catalog, request_key=posted_key, recent_messages=state.get("recent_messages", []),
                        date_before_clarification=state.get("date_before_clarification", ""),
                        multiday=state.get("multiday"),
                        chat_turns=state.get("chat_turns", []),
                        pending_fields=tools.blocking_fields(state),
                        pending_question=tools.draft_state(state).to_session_dict()["pending_question"],
                    )
                before_draft = tools.draft_state(state)
                trial_state, trial_context = deepcopy(state), dict(context)
                trial_state.pop("adjust", None)
                _dispatch(request, trip, trial_state, catalog, tool, arguments, trial_context)
                receipt = tools.reservation_receipt(state, trial_state, places)
                if receipt:
                    trial_context.setdefault("turn_notices", []).append(receipt)
                state, context = trial_state, trial_context
                if not trip and state.get("assisted") and tools.wants_draft_explanation(message):
                    context["draft_explanation"] = tools.explain_draft(state, query_reply=_query_reply(context) or None)
                state["recent_messages"] = [*state.get("recent_messages", []), message][-2:]
                changes = tools.change_summary(before_draft, tools.draft_state(state), catalog)
                context["latest_changes"] = changes
                reply = _chat_reply(tool, context, state, catalog)
                turn = {"user": message, "reply": reply, "tool": tool, "changes": changes,
                        "notices": context.get("turn_notices", []), "query_reply": _query_reply(context),
                        "explanation": bool(context.get("draft_explanation"))}
                state["chat_turns"] = [*state.get("chat_turns", []), turn][-12:]
                context["latest_reply_has_card"] = any(context.get(key) for key in
                                                       ("place_results", "trip_results", "next_url", "adjustment"))
                context["message_text"] = ""
            elif action == "generate" and editable:
                if not state.get("assisted"):
                    raise InvalidInput("请先告诉我你的出游需求。")
                _require_ready(state, catalog)
                if trip:
                    state.pop("pending", None)
                    pending = plans.stage_preview(
                        trip=trip, values=values, key=posted_key, assisted=state.get("assisted", False),
                        revision=state["revision"],
                    )
                    with _commit(request, trip, state, version, posted_key, payload_hash) as receipt:
                        trip.refresh_from_db(fields=["revision", "status"])
                        plans.check_editable(trip, pending["revision"])
                        if CatalogState.current() != pending["catalog_revision"]:
                            raise CatalogUpdated("景点资料已更新，请重新生成路线。")
                        state["pending"] = pending
                        receipt["url"] = reverse("planning:assistant_preview", args=[pk])
                    return redirect("planning:assistant_preview", pk=pk)
                prepared = plans.prepare_new_preview(
                    user=request.user, values=values, key=posted_key, assisted=state.get("assisted", False))
                with _commit(request, trip, state, version, posted_key, payload_hash) as receipt:
                    new_pk, search_error = plans.create_new_preview(
                        user=request.user, values=values, key=posted_key, assisted=state.get("assisted", False),
                        prepared=prepared,
                    )
                    state.clear()
                    state.update(values={}, revision=None)
                    receipt["url"] = reverse("planning:guided_result", args=[new_pk])
                if search_error:
                    messages.warning(request, search_error)
                return redirect("planning:guided_result", pk=new_pk)
            else:
                raise InvalidInput("请选择当前行程可用的操作。")
            return _success(request, trip, state, context, version, posted_key, payload_hash)
        except _ReceiptReplay as exc:
            return _replay_response(request, trip, exc.url)
        except tools.AssistantUnavailable:
            context["error"] = ("助手暂不可用。请使用引导规划或跨日规划继续安排。" if editable else
                                "助手暂不可用。请返回当前行程继续操作。")
            context["show_fallback_links"] = True
        except DomainError as exc:
            context["error"] = exc.message
        _refresh_session(request)
        if _wants_json(request):
            return _json_snapshot(request, trip, error=context["error"],
                                  show_fallback_links=context.get("show_fallback_links", False))
        response = redirect("planning:assistant_trip", pk=trip.pk) if trip else redirect("planning:assistant")
        flash = {"scope": _session_key(trip), "error": context["error"], "message_text": message[:1000],
                 "show_fallback_links": context.get("show_fallback_links", False)}
        payload = signing.dumps(flash, compress=True)
        # 为 Cookie 签名、属性及 Unicode 字符预留字节余量。
        while len(payload) > 2800:
            field = "message_text" if flash["message_text"] else "error"
            flash[field] = flash[field][:-100]
            payload = signing.dumps(flash, compress=True)
        response.set_signed_cookie("assistant_error", payload,
                                   max_age=120, httponly=True, samesite="Lax")
        return response
    try:
        flash = signing.loads(request.get_signed_cookie("assistant_error", max_age=120), max_age=120)
        if isinstance(flash, dict) and flash.get("scope") == _session_key(trip):
            context.update({key: flash[key] for key in ("error", "message_text", "show_fallback_links")})
    except (KeyError, signing.BadSignature):
        pass
    response = _render(request, trip, state, catalog, context, rotate_key=False)
    if "assistant_error" in request.COOKIES:
        response.delete_cookie("assistant_error", samesite="Lax")
    return response


def _render(request, trip, state, catalog, context, *, rotate_key):
    if rotate_key:
        state["key"] = uuid4().hex
    return render(request, "planning/assistant.html", _render_context(request, trip, state, catalog, context))


def _render_context(request, trip, state, catalog, context):
    if trip and "adjust" in state and "adjustment" not in context and trip.status == TripStatus.IN_PROGRESS:
        context["adjustment"] = _adjust_context(request, trip, state["adjust"])
    if state.get("query_results"):
        context["place_results"] = [{
            **row, **{key: date.fromisoformat(row[key]) if row.get(key) else None for key in ("day", "source_date")},
        } for row in state["query_results"]]
    attachments = state.get("attachments", {})
    context.update({key: value for key, value in attachments.items() if key != "trip_ids"})
    if "trip_ids" in attachments:
        context["trip_results"] = Trip.objects.filter(owner=request.user, pk__in=attachments["trip_ids"]).select_related("adopted_plan")
    if trip and trip.status == TripStatus.IN_PROGRESS:
        facts = tools.execution_context(trip)
        context["execution_summary"] = f"已完成 {len(facts['completed_codes'])} 处景点，尚未访问 {len(facts['remaining_order'])} 处。"
        if facts["reported_location_code"]:
            name = next((place["name"] for place in facts["position_choices"]
                         if place["code"] == facts["reported_location_code"]), facts["reported_location_code"])
            context["execution_summary"] += f"上次确认的位置：{name}。"
        context["execution_summary"] += "可以告诉我要调整哪处景点或返程安排。"
    _display_conditions(context, state, catalog)
    context["composer_placeholder"] = (
        "继续补充，或说说想改什么" if context.get("chat_turns") else
        "例如：我还在动物园，预计 14:30 离开" if trip and trip.status == TripStatus.IN_PROGRESS else
        "例如：预算改成 100 元" if trip else "说说你想怎么安排这趟旅行…")
    return context


def _pending(request, trip):
    return request.session.get(_session_key(trip), {}).get("pending")


def render_adjustment_failure(request, trip, adjustment, *, status):
    """在助手入口回显已保存的执行事实并提供重新尝试入口。"""
    state = _state(request, trip)
    catalog = tools.catalog_for(trip)
    for place in catalog.get("attractions", []):
        place.version = place.latest_version()
    response = _render(request, trip, state, catalog, {
        "trip": trip, "editable": False, "provider_available": tools.provider_available(),
        "adjustment": adjustment,
    }, rotate_key=True)
    response.status_code = status
    return response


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
