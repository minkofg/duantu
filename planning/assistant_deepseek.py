"""DeepSeek tool calls for the itinerary assistant, using the shared AI budget."""

import json
import math
from datetime import timedelta
from time import perf_counter

from django.utils import timezone

from aiadapter.client import parse_chat_body
from aiadapter.redact import redact_mapping
from aiadapter.errors import AiInFlight, AiInputTooLarge, BudgetExhausted, LiveDisabledError

from . import ai_budget, ai_services, management_metrics
from .errors import IdempotencyConflict, InvalidInput
from .idempotency import payload_hash
from .models import IdempotencyRecord
from .assistant_turn import FIELD_LABELS, normalize_decision, read_only_draft_explanation
from .assistant_request import build_request, RequestCapacityError

# Longer than the configured maximum transport timeout (600 seconds).
IN_FLIGHT_MAX_AGE = timedelta(minutes=15)


def _text(description):
    return {"type": "string", "description": description}


def _list(description):
    return {"type": "array", "items": {"type": "string"}, "description": description}


def _tool(name, description, properties, *, required=()):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object", "properties": {
                    "reply": _text("可选的自然语言回复，业务条件另外填写"),
                    **properties,
                },
                "required": list(required), "additionalProperties": False,
            },
        },
    }


PLAN_PROPERTIES = {
    "trip_mode": {"type": "string", "enum": ["single", "multiday"],
                  "description": "用户本轮明确的行程类型；只玩一天为 single，跨日为 multiday，未改变时省略"},
    "trip_date": _text("明确的出游日期，YYYY-MM-DD"),
    "origin_code": _text("用户指定的预设起点编号，取自 origins"),
    "depart": _text("出发时刻，24 小时制 HH:MM"),
    "deadline": _text("行程最后一天返回原起点的截止时刻，单日为当天；‘最后一天晚上十点前回来’填22:00"),
    "budget_yuan": _text("单人门票预算，单位元，只填数字字符串，免费是 0"),
    "candidate_codes": _list("用户点名的候选景点编号。修改时列出更新后的完整清单"),
    "must_visit_codes": _list("明确说必去的景点编号。修改时保留其他必去景点"),
    "interest_tags": _list("兴趣标签，使用 interest_tags 中的名称"),
    "reservation_preference": {"type": "string", "enum": ["not_required", "any"],
                               "description": "用户只想去无需预约景点时填not_required；明确取消该偏好时填any"},
    "recommended_codes": _list("用户请助手挑选景点时提供的建议编号，供用户核对"),
    "reservation_codes": _list("用户明确确认在本次出游日期已经预约的景点编号，按日期返回完整列表"),
    "seed_order": _list("可选的推荐游览顺序，使用已选或推荐的景点编号"),
    "excluded_codes": _list("排除的景点编号，保留其他已排除项"),
    "recommendation_action": {"type": "string", "enum": ["recommend", "replace", "relax"],
        "description": "推荐recommend；替换replace；减少景点relax"},
    "uncertain_fields": _list("本轮有歧义的字段名，例如 depart、deadline、origin_code、reservation_codes"),
}
TRIP_PROPERTIES = {
    **PLAN_PROPERTIES,
    "departure_date": _text("跨日行程的出发日期，YYYY-MM-DD，未提到时省略"),
    "return_date": _text("跨日行程的返程日期，YYYY-MM-DD，未提到时省略"),
    "lodging_code": _text("住宿参考点编号，取自 origins 或 places，可与 origin_code 相同"),
    "daily_depart": _text("中间各天从住宿地出发的时刻，仅用户指定每天出发时间时填写"),
    "daily_deadline": _text("中间各天最晚回到住宿地的时刻，仅用户明确说每天/每晚时填写；不表示最后一天返程"),
    "reservation_lines": _list("跨日已确认预约的完整列表，格式为 YYYY-MM-DD 景点编号"),
}
TOOLS = [
    _tool("chat", "普通交流、回答使用问题或提出需要澄清的问题", {
        **TRIP_PROPERTIES,
        "reply": _text("直接给用户的自然语言回复"),
    }, required=("reply",)),
    _tool("find_places", "查某个景点的门票、开放时间、预约等资料", {
        "query": _text("单个景点名称、名称关键词或目录中的景点编号"),
        "trip_date": _text("用户查询的日期，YYYY-MM-DD。没有提到则省略"),
    }, required=("query",)),
    _tool("find_trips", "查询用户自己的已有行程", {
        "query": _text("行程名称或日期关键词。查最近行程时省略"),
    }),
    _tool("use_saved_places", "读取本人收藏并加入本次候选，不自动设必去", {
        "mode": {"type":"string", "enum":["append","replace"], "description":"加入候选append；只按收藏选点replace"},
        "require_all": {"type":"string", "enum":["yes"], "description":"本轮明确说收藏全部必去才填yes，否则省略"},
    }),
    _tool("plan_trip", "创建路线，或者补充待确认的出游条件", TRIP_PROPERTIES),
    _tool("revise_trip", "修改当前未开始行程的路线条件", TRIP_PROPERTIES),
    _tool("explain_multiday_request", "整理跨日自驾的日期、住宿地和路线条件",
          TRIP_PROPERTIES),
    _tool("adjust_remaining", "根据执行中的当前位置、时间或跳过要求调整剩余路线", {
        "location_code": _text("用户明确说的当前位置编号，必须来自目录"),
        "adjust_time": _text("用户报告的当前时刻，24 小时制 HH:MM"),
        "adjust_leave": _text("用户给出的预计离开时刻，24 小时制 HH:MM"),
        "skip_codes": _list("用户明确想跳过的景点编号"),
    }),
    _tool("open_publish_preview", "打开当前行程的分享或发布预览", {}),
]
TOOL_PARAMETERS = {item["function"]["name"]: item["function"]["parameters"] for item in TOOLS}
INSTRUCTIONS = (
    "你是长沙自驾行程助手，支持单日与跨日。像聊天一样理解口语、简称、半句话和连续补充，结合conversation、conditions和today。"
    "用工具处理查询和条件修改，普通交流可用chat。每轮只提交变化字段；未提到的条件由后台保留。reply不会修改条件，不能只在文字里声称已修改。"
    "先记下听懂的部分，不必等所有条件齐全。缺信息时自然追问；仅真正含糊的字段放入uncertain_fields。"
    "出发日、返程日、预约日分别填写；跨日补充用explain_multiday_request。已有出发日时‘22号回来’结合其月份理解，返程须晚于出发。"
    "最后一天回原起点用deadline，每天回住宿用daily_deadline。原来早上7点改8点提交depart=08:00；晚上返回改八点半提交deadline=20:30。"
    "budget_yuan是单人门票预算；两个人门票合计300填150。人数或门票口径不明则问清，不能把酒店油费算作门票预算。明确单人金额照实记录。"
    "地点匹配origins和places，不代用户选起点。短答对应上一轮问题：问住宿后答‘在五一广场附近’填lodging_code，住宿可与起点相同。范围外地点要说明。"
    "用户交给你推荐时用recommendation_action=recommend，可同时给recommended_codes；后台查询真实资料补候选，勿只承诺推荐。必去要求单独保存。"
    "用户说按收藏或心愿清单安排时调用use_saved_places，可与日期预算修改一起调用。收藏是长期保存，不等于本次必去。"
    "取消预约并换景点时，移除该处候选、必去及对应预约行，保留其他景点与预约，使用replace；想减少景点、别太赶用relax。"
    "只想免预约填reservation_preference=not_required。已预约须有用户明确确认和适用日期，跨日用reservation_lines，取消用空列表或移除对应行。"
    "查票价、开放时间、预约入口与路线结果使用相应工具。解释只描述实际条件和已执行的动作；可解释尚未完成的操作，不虚构已成功。"
    "执行中结合execution的已完成、剩余站点与上次确认位置；跳过仅从skippable_codes选，“这里”指代不明确时追问景点。"
    "reported_time是上次报告时间，server_time是今天服务器时刻；返回截止时间不是当前时间。调整预览需用户核对后应用。"
)
STAGE = "assistant-tools"


def _settle(reservation, result):
    if result.error_code == AiInputTooLarge.code:
        ai_budget.release(reservation=reservation, note="输入超过上限，未发送请求")
        return
    usage = result.chat.usage if result.chat else None
    if usage is None and result.raw and result.raw.status_code == 200:
        parsed, _ = parse_chat_body(result.raw.body_text, allow_tools=True)
        usage = parsed.get("usage")
    ai_budget.settle(
        reservation=reservation, usage=usage,
        actual_micros=ai_budget.micros_from_usage(reservation=reservation, usage=usage),
    )


READ_ONLY_TOOLS = frozenset({"find_places", "find_trips"})
INTERNAL_ARGUMENT_KEYS = frozenset({"_notices", "_cancel_reservation_codes", "_invalid_booking_date", "undated_reservation_codes"})
TOOL_LABELS = {
    "use_saved_places": "导入收藏景点",
    "adjust_remaining": "剩余路线调整",
    "open_publish_preview": "分享预览",
    "find_places": "景点查询",
    "find_trips": "行程查询",
}
ADJUST_LABELS = {
    "location_code": "当前位置",
    "adjust_time": "当前时间",
    "adjust_leave": "预计离开时间",
    "skip_codes": "跳过景点",
}


def normalize_tool_arguments(name, arguments):
    """Coerce unambiguous slight type deviations (e.g. numeric budget) without guessing intent."""
    if not isinstance(arguments, dict) or name not in TOOL_PARAMETERS:
        return arguments
    properties = TOOL_PARAMETERS[name]["properties"]
    normalized = {}
    for key, value in arguments.items():
        spec = properties.get(key)
        if key == "budget_yuan" and not isinstance(value, bool) and isinstance(value, (int, float)):
            if not math.isfinite(value):
                normalized[key] = value
            elif isinstance(value, float) and value.is_integer():
                normalized[key] = str(int(value))
            else:
                normalized[key] = str(value)
        elif spec and spec.get("type") == "string" and isinstance(value, str):
            normalized[key] = value.strip()
        else:
            normalized[key] = value
    return normalized


def valid_tool_arguments(arguments, name, *, allow_internal=False):
    if name not in TOOL_PARAMETERS or not isinstance(arguments, dict):
        return False
    parameters = TOOL_PARAMETERS[name]
    properties = parameters["properties"]
    keys = set(arguments) - INTERNAL_ARGUMENT_KEYS if allow_internal else set(arguments)
    if not keys <= properties.keys():
        return False
    if any(not isinstance(arguments.get(key), str) or not arguments[key].strip()
           for key in parameters["required"]):
        return False
    for key in keys:
        value = arguments[key]
        if properties[key]["type"] == "string" and isinstance(value, str):
            if "enum" in properties[key] and value not in properties[key]["enum"]:
                return False
            continue
        if properties[key]["type"] == "array" and isinstance(value, list) and all(
            isinstance(item, str) for item in value
        ):
            continue
        return False
    return True


def unsaved_change_labels(calls):
    labels = []
    for call in calls:
        name = call.get("tool") or call.get("name")
        arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
        if name in TOOL_LABELS and name != "adjust_remaining":
            labels.append(TOOL_LABELS[name])
            continue
        matched = []
        mapping = ADJUST_LABELS if name == "adjust_remaining" else FIELD_LABELS
        for key in arguments:
            if key in mapping:
                matched.append(mapping[key])
        labels.extend(matched or [TOOL_LABELS.get(name, "出游条件")])
    return list(dict.fromkeys(labels))


def _decision(result):
    if not result.ok:
        if result.error_code == AiInputTooLarge.code:
            return {"error": "input_too_large"}
        if ((result.chat and result.chat.finish_reason == "length")
                or (result.error_code == "AI_INCOMPLETE" and result.detail.get("finish_reason") == "length")):
            return {"error": "invalid_tool", "diagnostic": {
                "reason": "finish_reason=length",
                "detail": redact_mapping(dict(result.detail), limit=1000),
            }}
        return {"error": "unavailable", "code": result.error_code}
    calls = result.chat.tool_calls
    if not calls and result.chat.content.strip():
        return {"tool": "chat", "arguments": {"reply": result.chat.content.strip()}}
    decisions = []
    invalid_calls = []
    for call in calls:
        if not isinstance(call, dict) or call.get("type") != "function":
            invalid_calls.append({"name": "", "arguments": {}})
            continue
        function = call.get("function")
        if isinstance(function, dict):
            name = function.get("name")
            raw_arguments = function.get("arguments")
            if isinstance(name, str) and name in TOOL_PARAMETERS and isinstance(raw_arguments, str):
                try:
                    arguments = json.loads(raw_arguments)
                except (ValueError, RecursionError):
                    arguments = None
                arguments = normalize_tool_arguments(name, arguments)
                if valid_tool_arguments(arguments, name):
                    decisions.append({"tool": name, "arguments": arguments})
                    continue
                invalid_calls.append({"name": name, "arguments": arguments if isinstance(arguments, dict) else {}})
                continue
            invalid_calls.append({"name": name if isinstance(name, str) else "", "arguments": {}})
        else:
            invalid_calls.append({"name": "", "arguments": {}})
    if decisions and not invalid_calls:
        if len(decisions) == 1:
            return decisions[0]
        return {"tool": "batch", "arguments": {"calls": decisions}}
    diagnostic = {"reason": "工具名、字段或参数类型不符合协议",
                  "tool_calls": redact_mapping(list(calls), limit=3000)}
    queries = [decision for decision in decisions if decision["tool"] in READ_ONLY_TOOLS]
    invalid_non_changes = [item for item in invalid_calls if item["name"] in (*READ_ONLY_TOOLS, "chat", "")]
    if queries and not invalid_non_changes:
        discarded_changes = [d for d in decisions if d["tool"] not in READ_ONLY_TOOLS] + invalid_calls
        labels = unsaved_change_labels(discarded_changes)
        notice = (f"部分工具参数无法核验，本轮以下修改未保存：{'、'.join(labels)}。"
                  if labels else "部分工具参数无法核验，本轮修改未保存。")
        return {"tool": "batch", "arguments": {
            "calls": queries, "_notices": [notice],
        }, "discarded_tools": diagnostic}
    return {"error": "invalid_tool", "diagnostic": diagnostic}


def _valid_arguments(arguments, name):
    return valid_tool_arguments(arguments, name)


def _checked(response):
    error = response.get("error")
    if error == "input_too_large":
        raise InvalidInput("当前请求超出助手单次处理容量，出游条件已保留。可精简本轮描述后再发送，条件齐备后也可直接在「出游安排」生成路线。")
    if error == "invalid_tool":
        raise InvalidInput("这次回复没能处理好，已有安排已保留，请再发一次。")
    if error in ("system_error", "expired"):
        raise InvalidInput("这次助手请求已结束，已有安排已保留，请重新发送。")
    if error == "budget":
        raise BudgetExhausted("系统 AI 预算不足。")
    if error:
        raise LiveDisabledError("暂时无法连接 DeepSeek。")
    return response


def _intent_digest(intent):
    context = intent["context"]
    stable_context = {key: value for key, value in context.items() if key != "today"}
    execution = stable_context.get("execution")
    if execution is not None:
        stable_context["execution"] = {
            key: value for key, value in execution.items() if key != "server_time"
        }
    return payload_hash({**intent, "context": stable_context})


def _finish(record, response):
    pending = IdempotencyRecord.objects.filter(pk=record.pk, response_json={})
    if pending.update(response_json=response):
        return response
    record.refresh_from_db(fields=["response_json"])
    return record.response_json


def interpret(*, message, context, user, trip_id, request_key):
    """Claim a request before reserving budget or making the single network call."""
    intent = {"trip": trip_id, "message": message, "context": context}
    digest = _intent_digest(intent)
    record, created = IdempotencyRecord.objects.get_or_create(
        owner=user, scope="assistant-deepseek", key=request_key, defaults={"payload_hash": digest},
    )
    if record.payload_hash != digest and record.payload_hash != payload_hash(intent):
        raise IdempotencyConflict("这次提交已经更新，请刷新后重试。")
    if not created:
        if record.response_json:
            return _checked(record.response_json)
        if timezone.now() - record.created_at < IN_FLIGHT_MAX_AGE:
            raise AiInFlight("助手正在处理这次请求。")
        # A worker may have already sent and settled the call. Expiry closes the
        # claim without issuing another call or modifying its ledger entry.
        return _checked(_finish(record, {"error": "expired"}))

    started, observation = perf_counter(), {}
    try:
        try:
            client = ai_services.build_client()
        except (OSError, ValueError):
            response = {"error": "unavailable"}
        else:
            response = _call(client, message=message, context=context, observation=observation)
        response = _finish(record, response)
    except Exception:
        response = _finish(record, {"error": "system_error"})
        management_metrics.record_assistant(record, response,
            duration_ms=round((perf_counter() - started) * 1000), observation=observation)
        raise
    management_metrics.record_assistant(record, response,
        duration_ms=round((perf_counter() - started) * 1000), observation=observation)
    return _checked(response)


def _call(client, *, message, context, observation=None):
    if not client.config.live_available:
        return {"error": "unavailable"}
    reservation, blockers = ai_services._reserve_for_call(config=client.config, is_mock=False, stage=STAGE)
    if blockers:
        return {"error": "budget"}
    if observation is not None:
        observation.update(call_uid=reservation.call_uid, model=client.config.model_id)
    try:
        packet = build_request(instructions=INSTRUCTIONS, context=context, message=message,
                               config=client.config, tools=TOOLS)
    except RequestCapacityError:
        ai_budget.release(reservation=reservation, note="请求内容超出处理容量，未发送请求")
        return {"error": "input_too_large"}
    if observation is not None:
        observation.update(input_bytes=packet.input_bytes, history_messages_removed=packet.history_messages_removed)
    result = client.chat_messages(messages=packet.messages, tools=packet.tools, tool_choice="required")
    _settle(reservation, result)
    decision = _decision(result)
    if (decision.get("error") == "invalid_tool"
            and (not context.get("trip_status") or context.get("trip_status") == "not_started")
            and (context.get("conditions") or context.get("multiday") or context.get("recent_query_result"))
            and read_only_draft_explanation(message)):
        # Explain verified draft facts in the view; never execute or repair partial JSON.
        decision = {"tool": "chat", "arguments": {"reply": "我按已经记录的出游条件说明安排。"},
                    "recovered_from": decision}
    decisions = decision["arguments"]["calls"] if decision.get("tool") == "batch" else [decision]
    for item in decisions:
        arguments = item.get("arguments", {})
        origin = arguments.get("origin_code")
        if origin and origin != context.get("conditions", {}).get("origin_code"):
            selected = next((item for item in context.get("origins", []) if item["code"] == origin), {})
            aliases = [selected.get("name", ""), origin, *selected.get("aliases", [])]
            user_messages = [message, *context.get("recent_messages", [])]
            user_messages.extend(item["content"] for item in context.get("conversation", []) if item["role"] == "user")
            if selected and not any(alias and alias in text for alias in aliases for text in user_messages):
                arguments.pop("origin_code", None)
    return normalize_decision(decision, message=message, context=context)
